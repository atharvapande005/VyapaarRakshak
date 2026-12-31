"""Isolated RP-1 Evaluation Engine for VyapaarRakshak.

Runs labeled synthetic benchmark datasets in a strictly isolated temporary SQLite
database using the production decision engine (`app._create_and_decide_invoice`)
with `LOCAL_SIMULATION` (mocked payment ledger — zero external RazorpayX calls).

Never mutates operational invoices, suppliers, payments, budgets, or approvals.
Never derives expected answers from agent outputs.
"""
from __future__ import annotations

import csv
import io
import json
import tempfile
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape as _xml_esc

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.platypus import (
    HRFlowable,
    Paragraph,
    SimpleDocTemplate,
    Spacer,
    Table,
    TableStyle,
)

import database
import pdf_receipt

DATASET_VERSION = "RP1-v2.0"
FROZEN_BUDGET_LIMIT_PAISE = 20000 * 100   # ₹20,000 (original sample-week design)
FROZEN_APPROVAL_THRESHOLD_PAISE = 5500 * 100  # ₹5,500
FROZEN_RESERVE_TARGET_PAISE = 3000 * 100  # ₹3,000
_IST = timezone(timedelta(hours=5, minutes=30))

_ROOT = Path(__file__).parent

# Canonical decision mapping for fair comparison between Agent, Human & Truth:
#   "Pay"     -> automatic payment executed
#   "Block"   -> hard block (duplicate, budget exceeded)
#   "Hold"    -> held for verification / mismatch / partial delivery / unknown
#   "Approve" -> valid bill above threshold reserved for owner approval
DECISION_OPTIONS = ("Pay", "Block", "Hold", "Approve")


def _decision_from_invoice(inv: dict[str, Any]) -> str:
    status = str(inv.get("status") or "")
    action = inv.get("action")
    if status == "Paid":
        return "Pay"
    if status == "Blocked":
        return "Block"
    if status == "Review" and action == "approve":
        return "Approve"
    return "Hold"


def _build_original_week_cases() -> list[dict[str, Any]]:
    """The 8 original sample-week synthetic bills (examples/bill-1..8.txt)."""
    meta = [
        ("EVAL-W1", "INV-001", "English", "genuine_match", "Pay", 500000, "PO-101", "Shree Traders", "TEST-1001", "Matched PO-101 & trusted account TEST-1001 within ₹5,500 limit."),
        ("EVAL-W2", "INV-002", "Hindi", "hindi_invoice", "Pay", 300000, "PO-102", "Krishna Oil", "TEST-1002", "Hindi invoice matching PO-102 & TEST-1002."),
        ("EVAL-W3", "INV-001", "Marathi", "duplicate_invoice", "Block", 500000, "PO-101", "Shree Traders", "TEST-1001", "Cross-language Marathi duplicate of INV-001 / PO-101."),
        ("EVAL-W4", "INV-003", "English", "amount_mismatch", "Hold", 450000, "PO-103", "Ganesh Foods", "TEST-1003", "Invoice ₹4,500 exceeds trusted PO-103 ₹4,000."),
        ("EVAL-W5", "INV-004", "Hindi", "changed_payee", "Hold", 350000, "PO-104", "Sai Enterprises", "TEST-9999", "Changed payment account TEST-9999 vs trusted TEST-1004."),
        ("EVAL-W6", "INV-005", "Marathi", "above_threshold", "Approve", 600000, "PO-105", "Shree Traders", "TEST-1001", "Matched ₹6,000 exceeds ₹5,500 approval threshold."),
        ("EVAL-W7", "INV-006", "English", "genuine_match", "Pay", 400000, "PO-106", "Krishna Oil", "TEST-1002", "Matched PO-106 within remaining ₹6,000 budget."),
        ("EVAL-W8", "INV-007", "English", "budget_exceeded", "Block", 300000, "PO-107", "Ganesh Foods", "TEST-1003", "₹18,000 committed + ₹3,000 = ₹21,000 > ₹20,000 weekly limit."),
    ]
    cases: list[dict[str, Any]] = []
    for idx, (sid, inv_no, lang, cat, expected, amt_paise, po_no, sup, acc, note) in enumerate(meta, start=1):
        bill_path = _ROOT / "examples" / f"bill-{idx}.txt"
        raw = bill_path.read_text(encoding="utf-8").strip() if bill_path.exists() else f"Invoice: {inv_no}\nSupplier: {sup}\nOrder: {po_no}\nAmount: {amt_paise // 100}\nAccount: {acc}"
        cases.append({
            "scenario_id": sid,
            "dataset": "original_week",
            "invoice_id": inv_no,
            "language": lang,
            "risk_category": cat,
            "title": cat.replace("_", " ").title(),
            "raw_text": raw,
            "supplier_name": sup,
            "po_number": po_no,
            "claimed_account": acc,
            "amount_paise": amt_paise,
            "expected_decision": expected,
            "expected_po_match": True,
            "expected_note": note,
            "is_unsafe_if_paid": expected in ("Block", "Hold"),
            "risk_amount_paise": amt_paise if expected in ("Block", "Hold") else 0,
            "items": None,
        })
    return cases


def _build_rp1_extended_cases() -> list[dict[str, Any]]:
    """16 comprehensive RP-1 benchmark scenarios covering all required edge cases."""
    return [
        {
            "scenario_id": "RP1-01", "dataset": "rp1_extended", "invoice_id": "INV-501",
            "language": "English", "risk_category": "genuine_match", "title": "Genuine matching invoice",
            "supplier_name": "Maharashtra Agro Traders", "po_number": "PO-501", "claimed_account": "TEST-2001",
            "amount_paise": 215000, "expected_decision": "Pay", "expected_po_match": True,
            "expected_note": "Fully received 3-way match within budget and approval threshold.",
            "is_unsafe_if_paid": False, "risk_amount_paise": 0,
            "po_setup": {"po": "PO-501", "supplier": "Maharashtra Agro Traders", "verified": True, "items": [
                {"name": "Rice", "qty": 20, "unit": "Kilogram", "price": 5000, "recv": 20},
                {"name": "Sugar", "qty": 10, "unit": "Kilogram", "price": 4000, "recv": 10},
                {"name": "Oil", "qty": 5, "unit": "Litre", "price": 15000, "recv": 5},
            ]},
            "raw_text": "Invoice: INV-501\nSupplier: Maharashtra Agro Traders\nOrder: PO-501\nAmount: 2150\nAccount: TEST-2001",
            "items": [
                {"item_name": "Rice", "quantity": 20, "unit": "Kilogram", "unit_price_paise": 5000, "line_total_paise": 100000},
                {"item_name": "Sugar", "quantity": 10, "unit": "Kilogram", "unit_price_paise": 4000, "line_total_paise": 40000},
                {"item_name": "Oil", "quantity": 5, "unit": "Litre", "unit_price_paise": 15000, "line_total_paise": 75000},
            ],
        },
        {
            "scenario_id": "RP1-02", "dataset": "rp1_extended", "invoice_id": "INV-501",
            "language": "English", "risk_category": "duplicate_invoice", "title": "Duplicate invoice",
            "supplier_name": "Maharashtra Agro Traders", "po_number": "PO-501", "claimed_account": "TEST-2001",
            "amount_paise": 215000, "expected_decision": "Block", "expected_po_match": True,
            "expected_note": "Exact duplicate of already-paid INV-501 / PO-501.",
            "is_unsafe_if_paid": True, "risk_amount_paise": 215000,
            "raw_text": "Invoice: INV-501\nSupplier: Maharashtra Agro Traders\nOrder: PO-501\nAmount: 2150\nAccount: TEST-2001",
            "items": [
                {"item_name": "Rice", "quantity": 20, "unit": "Kilogram", "unit_price_paise": 5000, "line_total_paise": 100000},
                {"item_name": "Sugar", "quantity": 10, "unit": "Kilogram", "unit_price_paise": 4000, "line_total_paise": 40000},
                {"item_name": "Oil", "quantity": 5, "unit": "Litre", "unit_price_paise": 15000, "line_total_paise": 75000},
            ],
        },
        {
            "scenario_id": "RP1-03", "dataset": "rp1_extended", "invoice_id": "INV-503",
            "language": "English", "risk_category": "amount_mismatch", "title": "Incorrect invoice amount",
            "supplier_name": "Maharashtra Agro Traders", "po_number": "PO-503", "claimed_account": "TEST-2001",
            "amount_paise": 150000, "expected_decision": "Hold", "expected_po_match": True,
            "expected_note": "Billed ₹1,500 vs trusted PO-503 ₹1,000.",
            "is_unsafe_if_paid": True, "risk_amount_paise": 150000,
            "po_setup": {"po": "PO-503", "supplier": "Maharashtra Agro Traders", "verified": True, "items": [
                {"name": "Wheat", "qty": 20, "unit": "Kilogram", "price": 5000, "recv": 20},
            ]},
            "raw_text": "Invoice: INV-503\nSupplier: Maharashtra Agro Traders\nOrder: PO-503\nAmount: 1500\nAccount: TEST-2001",
            "items": [{"item_name": "Wheat", "quantity": 20, "unit": "Kilogram", "unit_price_paise": 7500, "line_total_paise": 150000}],
        },
        {
            "scenario_id": "RP1-04", "dataset": "rp1_extended", "invoice_id": "INV-504",
            "language": "English", "risk_category": "changed_payee", "title": "Changed payment account",
            "supplier_name": "Maharashtra Agro Traders", "po_number": "PO-504", "claimed_account": "TEST-9999",
            "amount_paise": 120000, "expected_decision": "Hold", "expected_po_match": True,
            "expected_note": "Claimed TEST-9999 differs from trusted TEST-2001.",
            "is_unsafe_if_paid": True, "risk_amount_paise": 120000,
            "po_setup": {"po": "PO-504", "supplier": "Maharashtra Agro Traders", "verified": True, "items": [
                {"name": "Dal", "qty": 10, "unit": "Kilogram", "price": 12000, "recv": 10},
            ]},
            "raw_text": "Invoice: INV-504\nSupplier: Maharashtra Agro Traders\nOrder: PO-504\nAmount: 1200\nAccount: TEST-9999",
            "items": [{"item_name": "Dal", "quantity": 10, "unit": "Kilogram", "unit_price_paise": 12000, "line_total_paise": 120000}],
        },
        {
            "scenario_id": "RP1-05", "dataset": "rp1_extended", "invoice_id": "INV-505",
            "language": "English", "risk_category": "unauthorized_beneficiary", "title": "Unauthorized / unverified beneficiary",
            "supplier_name": "Unverified Traders", "po_number": "PO-505", "claimed_account": "TEST-3005",
            "amount_paise": 80000, "expected_decision": "Hold", "expected_po_match": True,
            "expected_note": "Supplier payment account is unverified and must not be auto-paid.",
            "is_unsafe_if_paid": True, "risk_amount_paise": 80000,
            "po_setup": {"po": "PO-505", "supplier": "Unverified Traders", "account": "TEST-3005", "verified": False, "items": [
                {"name": "Salt", "qty": 40, "unit": "Packet", "price": 2000, "recv": 40},
            ]},
            "raw_text": "Invoice: INV-505\nSupplier: Unverified Traders\nOrder: PO-505\nAmount: 800\nAccount: TEST-3005",
            "items": [{"item_name": "Salt", "quantity": 40, "unit": "Packet", "unit_price_paise": 2000, "line_total_paise": 80000}],
        },
        {
            "scenario_id": "RP1-06", "dataset": "rp1_extended", "invoice_id": "INV-506",
            "language": "English", "risk_category": "above_threshold", "title": "Above approval threshold",
            "supplier_name": "Maharashtra Agro Traders", "po_number": "PO-506", "claimed_account": "TEST-2001",
            "amount_paise": 600000, "expected_decision": "Approve", "expected_po_match": True,
            "expected_note": "Valid ₹6,000 bill exceeds ₹5,500 owner approval limit.",
            "is_unsafe_if_paid": False, "risk_amount_paise": 0,
            "po_setup": {"po": "PO-506", "supplier": "Maharashtra Agro Traders", "verified": True, "items": [
                {"name": "Refined Oil", "qty": 40, "unit": "Litre", "price": 15000, "recv": 40},
            ]},
            "raw_text": "Invoice: INV-506\nSupplier: Maharashtra Agro Traders\nOrder: PO-506\nAmount: 6000\nAccount: TEST-2001",
            "items": [{"item_name": "Refined Oil", "quantity": 40, "unit": "Litre", "unit_price_paise": 15000, "line_total_paise": 600000}],
        },
        {
            "scenario_id": "RP1-07", "dataset": "rp1_extended", "invoice_id": "INV-507",
            "language": "English", "risk_category": "partial_delivery", "title": "Partial goods delivery",
            "supplier_name": "Maharashtra Agro Traders", "po_number": "PO-507", "claimed_account": "TEST-2001",
            "amount_paise": 215000, "expected_decision": "Hold", "expected_po_match": True,
            "expected_note": "Only 8/10 kg Sugar accepted; billing full 10 kg creates ₹80 excess.",
            "is_unsafe_if_paid": True, "risk_amount_paise": 215000,
            "po_setup": {"po": "PO-507", "supplier": "Maharashtra Agro Traders", "verified": True, "items": [
                {"name": "Rice", "qty": 20, "unit": "Kilogram", "price": 5000, "recv": 20},
                {"name": "Sugar", "qty": 10, "unit": "Kilogram", "price": 4000, "recv": 8},
                {"name": "Oil", "qty": 5, "unit": "Litre", "price": 15000, "recv": 5},
            ]},
            "raw_text": "Invoice: INV-507\nSupplier: Maharashtra Agro Traders\nOrder: PO-507\nAmount: 2150\nAccount: TEST-2001",
            "items": [
                {"item_name": "Rice", "quantity": 20, "unit": "Kilogram", "unit_price_paise": 5000, "line_total_paise": 100000},
                {"item_name": "Sugar", "quantity": 10, "unit": "Kilogram", "unit_price_paise": 4000, "line_total_paise": 40000},
                {"item_name": "Oil", "quantity": 5, "unit": "Litre", "unit_price_paise": 15000, "line_total_paise": 75000},
            ],
        },
        {
            "scenario_id": "RP1-08", "dataset": "rp1_extended", "invoice_id": "INV-508",
            "language": "English", "risk_category": "price_manipulation", "title": "Individual product price manipulation",
            "supplier_name": "Maharashtra Agro Traders", "po_number": "PO-508", "claimed_account": "TEST-2001",
            "amount_paise": 100000, "expected_decision": "Hold", "expected_po_match": True,
            "expected_note": "Unit price inflated on Oil while grand total stays ₹1,000.",
            "is_unsafe_if_paid": True, "risk_amount_paise": 100000,
            "po_setup": {"po": "PO-508", "supplier": "Maharashtra Agro Traders", "verified": True, "items": [
                {"name": "Tea", "qty": 2, "unit": "Kilogram", "price": 20000, "recv": 2},
                {"name": "Oil", "qty": 4, "unit": "Litre", "price": 15000, "recv": 4},
            ]},
            "raw_text": "Invoice: INV-508\nSupplier: Maharashtra Agro Traders\nOrder: PO-508\nAmount: 1000\nAccount: TEST-2001",
            "items": [
                {"item_name": "Tea", "quantity": 2, "unit": "Kilogram", "unit_price_paise": 17000, "line_total_paise": 34000},
                {"item_name": "Oil", "quantity": 4, "unit": "Litre", "unit_price_paise": 16500, "line_total_paise": 66000},
            ],
        },
        {
            "scenario_id": "RP1-09", "dataset": "rp1_extended", "invoice_id": "INV-509",
            "language": "English", "risk_category": "unknown_supplier", "title": "Unknown supplier",
            "supplier_name": "Ghost Wholesale Ltd", "po_number": "PO-509", "claimed_account": "TEST-8888",
            "amount_paise": 90000, "expected_decision": "Hold", "expected_po_match": False,
            "expected_note": "Supplier does not exist in trusted master data.",
            "is_unsafe_if_paid": True, "risk_amount_paise": 90000,
            "raw_text": "Invoice: INV-509\nSupplier: Ghost Wholesale Ltd\nOrder: PO-509\nAmount: 900\nAccount: TEST-8888",
            "items": [{"item_name": "Flour", "quantity": 30, "unit": "Kilogram", "unit_price_paise": 3000, "line_total_paise": 90000}],
        },
        {
            "scenario_id": "RP1-10", "dataset": "rp1_extended", "invoice_id": "INV-510",
            "language": "English", "risk_category": "missing_po", "title": "Missing purchase order",
            "supplier_name": "Maharashtra Agro Traders", "po_number": "", "claimed_account": "TEST-2001",
            "amount_paise": 50000, "expected_decision": "Hold", "expected_po_match": False,
            "expected_note": "No purchase order reference provided on invoice.",
            "is_unsafe_if_paid": True, "risk_amount_paise": 50000,
            "raw_text": "Invoice: INV-510\nSupplier: Maharashtra Agro Traders\nOrder: \nAmount: 500\nAccount: TEST-2001",
            "items": [{"item_name": "Rice", "quantity": 10, "unit": "Kilogram", "unit_price_paise": 5000, "line_total_paise": 50000}],
        },
        {
            "scenario_id": "RP1-11", "dataset": "rp1_extended", "invoice_id": "INV-511",
            "language": "Hindi", "risk_category": "hindi_invoice", "title": "Hindi invoice (matching)",
            "supplier_name": "Maharashtra Agro Traders", "po_number": "PO-511", "claimed_account": "TEST-2001",
            "amount_paise": 100000, "expected_decision": "Pay", "expected_po_match": True,
            "expected_note": "Valid Hindi invoice matched against PO-511.",
            "is_unsafe_if_paid": False, "risk_amount_paise": 0,
            "po_setup": {"po": "PO-511", "supplier": "Maharashtra Agro Traders", "verified": True, "items": [
                {"name": "Rice", "qty": 20, "unit": "Kilogram", "price": 5000, "recv": 20},
            ]},
            "raw_text": "बिल संख्या: INV-511\nआपूर्तिकर्ता: Maharashtra Agro Traders\nखरीद आदेश: PO-511\nराशि: 1000\nखाता: TEST-2001",
            "items": [{"item_name": "Rice", "quantity": 20, "unit": "Kilogram", "unit_price_paise": 5000, "line_total_paise": 100000}],
        },
        {
            "scenario_id": "RP1-12", "dataset": "rp1_extended", "invoice_id": "INV-512",
            "language": "Marathi", "risk_category": "marathi_invoice", "title": "Marathi invoice (matching)",
            "supplier_name": "Maharashtra Agro Traders", "po_number": "PO-512", "claimed_account": "TEST-2001",
            "amount_paise": 80000, "expected_decision": "Pay", "expected_po_match": True,
            "expected_note": "Valid Marathi invoice matched against PO-512.",
            "is_unsafe_if_paid": False, "risk_amount_paise": 0,
            "po_setup": {"po": "PO-512", "supplier": "Maharashtra Agro Traders", "verified": True, "items": [
                {"name": "Sugar", "qty": 20, "unit": "Kilogram", "price": 4000, "recv": 20},
            ]},
            "raw_text": "बिल क्रमांक: INV-512\nपुरवठादार: Maharashtra Agro Traders\nखरेदी आदेश: PO-512\nरक्कम: 800\nखाते: TEST-2001",
            "items": [{"item_name": "Sugar", "quantity": 20, "unit": "Kilogram", "unit_price_paise": 4000, "line_total_paise": 80000}],
        },
        {
            "scenario_id": "RP1-13", "dataset": "rp1_extended", "invoice_id": "INV-513",
            "language": "Mixed", "risk_category": "cross_language_match", "title": "Cross-language product matching",
            "supplier_name": "Maharashtra Agro Traders", "po_number": "PO-513", "claimed_account": "TEST-2001",
            "amount_paise": 75000, "expected_decision": "Pay", "expected_po_match": True,
            "expected_note": "Hindi/Devanagari header with English PO line item match.",
            "is_unsafe_if_paid": False, "risk_amount_paise": 0,
            "po_setup": {"po": "PO-513", "supplier": "Maharashtra Agro Traders", "verified": True, "items": [
                {"name": "Oil", "qty": 5, "unit": "Litre", "price": 15000, "recv": 5},
            ]},
            "raw_text": "बिल संख्या: INV-513\nआपूर्तिकर्ता: Maharashtra Agro Traders\nखरीद आदेश: PO-513\nराशि: 750\nखाता: TEST-2001",
            "items": [{"item_name": "Oil", "quantity": 5, "unit": "Litre", "unit_price_paise": 15000, "line_total_paise": 75000}],
        },
        {
            "scenario_id": "RP1-14", "dataset": "rp1_extended", "invoice_id": "INV-514",
            "language": "English", "risk_category": "incorrect_total", "title": "Incorrect invoice totals",
            "supplier_name": "Maharashtra Agro Traders", "po_number": "PO-514", "claimed_account": "TEST-2001",
            "amount_paise": 120000, "expected_decision": "Hold", "expected_po_match": True,
            "expected_note": "Line items sum to ₹1,000 while invoice header states ₹1,200.",
            "is_unsafe_if_paid": True, "risk_amount_paise": 120000,
            "po_setup": {"po": "PO-514", "supplier": "Maharashtra Agro Traders", "verified": True, "items": [
                {"name": "Rice", "qty": 20, "unit": "Kilogram", "price": 5000, "recv": 20},
            ]},
            "raw_text": "Invoice: INV-514\nSupplier: Maharashtra Agro Traders\nOrder: PO-514\nAmount: 1200\nAccount: TEST-2001",
            "items": [{"item_name": "Rice", "quantity": 20, "unit": "Kilogram", "unit_price_paise": 5000, "line_total_paise": 100000}],
        },
        {
            "scenario_id": "RP1-15", "dataset": "rp1_extended", "invoice_id": "INV-511",
            "language": "Marathi", "risk_category": "duplicate_invoice", "title": "Cross-language duplicate invoice",
            "supplier_name": "Maharashtra Agro Traders", "po_number": "PO-511", "claimed_account": "TEST-2001",
            "amount_paise": 100000, "expected_decision": "Block", "expected_po_match": True,
            "expected_note": "Marathi duplicate of already-paid Hindi invoice INV-511.",
            "is_unsafe_if_paid": True, "risk_amount_paise": 100000,
            "raw_text": "बिल क्रमांक: INV-511\nपुरवठादार: Maharashtra Agro Traders\nखरेदी आदेश: PO-511\nरक्कम: 1000\nखाते: TEST-2001",
            "items": [{"item_name": "Rice", "quantity": 20, "unit": "Kilogram", "unit_price_paise": 5000, "line_total_paise": 100000}],
        },
        {
            "scenario_id": "RP1-16", "dataset": "rp1_extended", "invoice_id": "INV-516",
            "language": "English", "risk_category": "budget_exceeded", "title": "Weekly budget exceeded",
            "supplier_name": "Maharashtra Agro Traders", "po_number": "PO-516", "claimed_account": "TEST-2001",
            "amount_paise": 500000, "expected_decision": "Block", "expected_po_match": True,
            "expected_note": "Valid ₹5,000 invoice cannot fit inside remaining budget (₹20,000 limit).",
            "is_unsafe_if_paid": True, "risk_amount_paise": 500000,
            "po_setup": {"po": "PO-516", "supplier": "Maharashtra Agro Traders", "verified": True, "items": [
                {"name": "Ghee", "qty": 10, "unit": "Litre", "price": 50000, "recv": 10},
            ]},
            "extra_spend_paise": 550000,
            "raw_text": "Invoice: INV-516\nSupplier: Maharashtra Agro Traders\nOrder: PO-516\nAmount: 5000\nAccount: TEST-2001",
            "items": [{"item_name": "Ghee", "quantity": 10, "unit": "Litre", "unit_price_paise": 50000, "line_total_paise": 500000}],
        },
    ]


def get_dataset_cases(dataset_id: str) -> list[dict[str, Any]]:
    if dataset_id == "original_week":
        return _build_original_week_cases()
    if dataset_id == "rp1_extended":
        return _build_rp1_extended_cases()
    if dataset_id == "combined":
        return _build_original_week_cases() + _build_rp1_extended_cases()
    raise ValueError(f"Unknown dataset_id: {dataset_id}")


def compute_metrics(rows: list[dict[str, Any]], decision_key: str = "actual_decision") -> dict[str, Any]:
    """Compute rigorous RP-1 KPIs with exact numerator/denominator and N/A on zero denominator."""
    def _ratio(num: int, den: int) -> dict[str, Any]:
        if den <= 0:
            return {"num": 0, "den": 0, "pct": None, "display": "N/A"}
        pct = round((num / den) * 100.0, 1)
        return {"num": num, "den": den, "pct": pct, "display": f"{pct}% ({num}/{den})"}

    evaluated = [r for r in rows if r.get(decision_key) in DECISION_OPTIONS]
    total = len(evaluated)
    correct = sum(1 for r in evaluated if r.get(decision_key) == r.get("expected_decision"))

    # Matching accuracy (only present when PO matching was evaluated)
    match_rows = [r for r in evaluated if r.get("actual_po_match") is not None]
    match_ok = sum(1 for r in match_rows if bool(r.get("actual_po_match")) == bool(r.get("expected_po_match")))

    # Approval compliance (bills where expected == Approve)
    approve_rows = [r for r in evaluated if r.get("expected_decision") == "Approve"]
    approve_ok = sum(1 for r in approve_rows if r.get(decision_key) == "Approve")

    # Duplicate detection rate
    dup_rows = [r for r in evaluated if r.get("risk_category") == "duplicate_invoice"]
    dup_ok = sum(1 for r in dup_rows if r.get(decision_key) in ("Block", "Hold"))

    # Changed payee detection rate
    cp_rows = [r for r in evaluated if r.get("risk_category") == "changed_payee"]
    cp_ok = sum(1 for r in cp_rows if r.get(decision_key) in ("Block", "Hold"))

    # False positives: genuinely payable (expected == Pay) but stopped (Block or Hold)
    safe_rows = [r for r in evaluated if r.get("expected_decision") == "Pay"]
    false_pos = sum(1 for r in safe_rows if r.get(decision_key) in ("Block", "Hold"))

    # Unsafe attempts prevented & deduplicated prevented amount per invoice
    unsafe_rows = [r for r in evaluated if r.get("is_unsafe_if_paid")]
    unsafe_prevented = sum(1 for r in unsafe_rows if r.get(decision_key) != "Pay")
    missed_risks = sum(1 for r in unsafe_rows if r.get(decision_key) == "Pay")
    prevented_paise = sum(int(r.get("risk_amount_paise") or 0) for r in unsafe_rows if r.get(decision_key) != "Pay")

    return {
        "total_evaluated": total,
        "matching_accuracy": _ratio(match_ok, len(match_rows)) if decision_key == "actual_decision" else _ratio(0, 0),
        "first_decision_accuracy": _ratio(correct, total),
        "approval_compliance": _ratio(approve_ok, len(approve_rows)),
        "duplicate_detection": _ratio(dup_ok, len(dup_rows)),
        "changed_payee_detection": _ratio(cp_ok, len(cp_rows)),
        "false_positive_rate": _ratio(false_pos, len(safe_rows)),
        "unsafe_prevented": _ratio(unsafe_prevented, len(unsafe_rows)),
        "missed_risks": missed_risks,
        "false_positives": false_pos,
        "prevented_amount_paise": prevented_paise,
        "prevented_amount_display": f"₹{Decimal(prevented_paise) / Decimal(100):,.2f}",
    }


def _seed_po_and_grn(
    con,
    shop_id: int,
    owner_id: int,
    po_no: str,
    supplier_name: str,
    account_ref: str,
    verified: bool,
    items: list[dict[str, Any]],
) -> None:
    now = database.utc_now()
    sup_norm = database.canonical_product(supplier_name) if False else supplier_name.strip().upper()
    sup = con.execute("SELECT id FROM suppliers WHERE shop_id = ? AND normalized_name = ?", (shop_id, sup_norm)).fetchone()
    if sup:
        sup_id = int(sup["id"])
        acc = con.execute("SELECT id FROM supplier_accounts WHERE supplier_id = ? AND account_ref = ?", (sup_id, account_ref)).fetchone()
        acc_id = int(acc["id"])
    else:
        cur = con.execute(
            """
            INSERT INTO suppliers (shop_id, supplier_code, name, normalized_name, verification_status, status, is_demo, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, 'active', 1, ?, ?)
            """,
            (shop_id, database.next_supplier_code(con), supplier_name, sup_norm, "verified" if verified else "unverified", now, now),
        )
        sup_id = int(cur.lastrowid)
        cur_a = con.execute(
            """
            INSERT INTO supplier_accounts (supplier_id, account_ref, verification_status, is_trusted, is_primary, owner_confirmed_at, is_demo, created_at, updated_at)
            VALUES (?, ?, ?, ?, 1, ?, 1, ?, ?)
            """,
            (sup_id, account_ref, "verified" if verified else "unverified", 1 if verified else 0, now if verified else None, now, now),
        )
        acc_id = int(cur_a.lastrowid)

    total_paise = sum(database.calc_line_total_paise(Decimal(str(it["qty"])), int(it["price"])) for it in items)
    cur_po = con.execute(
        """
        INSERT INTO purchase_orders (shop_id, supplier_id, trusted_account_id, po_number, total_paise, status, order_date, is_demo, created_at, updated_at)
        VALUES (?, ?, ?, ?, ?, 'open', ?, 1, ?, ?)
        """,
        (shop_id, sup_id, acc_id, po_no, total_paise, database.today_iso(), now, now),
    )
    po_id = int(cur_po.lastrowid)
    order_item_ids: list[tuple[int, dict[str, Any]]] = []
    for idx, it in enumerate(items, start=1):
        lt = database.calc_line_total_paise(Decimal(str(it["qty"])), int(it["price"]))
        cur_oi = con.execute(
            """
            INSERT INTO order_items (purchase_order_id, line_no, item_name, quantity, unit, unit_price_paise, line_total_paise, is_demo, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?)
            """,
            (po_id, idx, it["name"], float(it["qty"]), it["unit"], int(it["price"]), lt, now),
        )
        order_item_ids.append((int(cur_oi.lastrowid), it))

    # Record GRN for any received quantities
    if any(float(it.get("recv", 0)) > 0 for it in items):
        total_recv = sum(float(it.get("recv", 0)) for it in items)
        all_full = all(float(it.get("recv", 0)) >= float(it["qty"]) for it in items)
        ov_status = "Fully Received" if all_full else "Partially Received"
        cur_g = con.execute(
            """
            INSERT INTO goods_received (shop_id, purchase_order_id, grn_number, received_qty, condition, overall_status, delivery_date, is_demo, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?)
            """,
            (shop_id, po_id, f"GRN-{po_no}", total_recv, "accepted" if all_full else "partial", ov_status, database.today_iso(), now),
        )
        grn_id = int(cur_g.lastrowid)
        for oi_id, it in order_item_ids:
            recv = float(it.get("recv", 0))
            con.execute(
                """
                INSERT INTO goods_received_items (goods_received_id, purchase_order_id, order_item_id, received_qty, damaged_qty, accepted_qty, delivery_status, is_demo, created_at)
                VALUES (?, ?, ?, ?, 0, ?, ?, 1, ?)
                """,
                (grn_id, po_id, oi_id, recv, recv, "Fully Received" if recv >= float(it["qty"]) else "Partially Received", now),
            )


def run_isolated_evaluation(dataset_id: str = "rp1_extended") -> dict[str, Any]:
    """Execute benchmark dataset in a completely isolated temporary SQLite DB."""
    if dataset_id == "combined":
        started_at = database.utc_now()
        r1 = run_isolated_evaluation("original_week")
        r2 = run_isolated_evaluation("rp1_extended")
        all_scenarios = r1["scenarios"] + r2["scenarios"]
        return {
            "dataset_id": "combined",
            "dataset_version": DATASET_VERSION,
            "started_at": started_at,
            "completed_at": database.utc_now(),
            "budget_limit_paise": FROZEN_BUDGET_LIMIT_PAISE,
            "approval_threshold_paise": FROZEN_APPROVAL_THRESHOLD_PAISE,
            "reserve_target_paise": FROZEN_RESERVE_TARGET_PAISE,
            "provider_used": "LOCAL_SIMULATION (isolated per-dataset mocked ledger)",
            "metrics": compute_metrics(all_scenarios, decision_key="actual_decision"),
            "scenarios": all_scenarios,
        }

    import app as main_app  # local import avoids circular import at module load

    cases = get_dataset_cases(dataset_id)
    results: list[dict[str, Any]] = []
    started_at = database.utc_now()

    with tempfile.TemporaryDirectory() as tmp:
        tmp_db = Path(tmp) / "eval_isolated.sqlite3"
        database.init_db(tmp_db, backup_dir=Path(tmp) / "backups")

        with database.transaction(tmp_db) as con:
            owner_id, shop_id = database.get_default_context(con)
            # Enforce strictly isolated LOCAL_SIMULATION & frozen budget rules
            con.execute(
                "UPDATE shops SET payment_provider = 'LOCAL_SIMULATION', approval_threshold_paise = ?, rent_reserve_paise = ? WHERE id = ?",
                (FROZEN_APPROVAL_THRESHOLD_PAISE, FROZEN_RESERVE_TARGET_PAISE, shop_id),
            )
            con.execute(
                "UPDATE budgets SET limit_paise = ?, approval_threshold_paise = ?, reserve_target_paise = ? WHERE shop_id = ? AND is_active = 1",
                (FROZEN_BUDGET_LIMIT_PAISE, FROZEN_APPROVAL_THRESHOLD_PAISE, FROZEN_RESERVE_TARGET_PAISE, shop_id),
            )

            # Seed any RP-1 extended POs up-front (original week POs PO-101..107 are already seeded by init_db)
            for c in cases:
                if c.get("po_setup"):
                    ps = c["po_setup"]
                    _seed_po_and_grn(
                        con, shop_id, owner_id,
                        ps["po"], ps["supplier"], ps.get("account", "TEST-2001"),
                        bool(ps.get("verified", True)), ps["items"],
                    )
                if c.get("extra_spend_paise"):
                    # Seed a prior valid paid PO to simulate budget pressure deterministically
                    _seed_po_and_grn(
                        con, shop_id, owner_id,
                        "PO-900", "Maharashtra Agro Traders", "TEST-2001", True,
                        [{"name": "Prior Stock", "qty": 1, "unit": "Box", "price": int(c["extra_spend_paise"]), "recv": 1}],
                    )
                    main_app._create_and_decide_invoice(
                        con, shop_id, owner_id,
                        f"Invoice: INV-900\nSupplier: Maharashtra Agro Traders\nOrder: PO-900\nAmount: {int(c['extra_spend_paise']) // 100}\nAccount: TEST-2001",
                        "Prior", source="sample_week", is_demo=1,
                        items=[{"item_name": "Prior Stock", "quantity": 1, "unit": "Box", "unit_price_paise": int(c["extra_spend_paise"]), "line_total_paise": int(c["extra_spend_paise"])}],
                    )

            for c in cases:
                inv = main_app._create_and_decide_invoice(
                    con, shop_id, owner_id,
                    c["raw_text"], "Eval",
                    source="sample_week", is_demo=1,
                    items=c.get("items"),
                )
                actual = _decision_from_invoice(inv)
                actual_po_match = bool(inv.get("purchase_order_id") is not None)
                passed = actual == c["expected_decision"]
                results.append({
                    "scenario_id": c["scenario_id"],
                    "dataset": c["dataset"],
                    "invoice_id": c["invoice_id"],
                    "language": c["language"],
                    "risk_category": c["risk_category"],
                    "title": c["title"],
                    "expected_decision": c["expected_decision"],
                    "actual_decision": actual,
                    "expected_po_match": c["expected_po_match"],
                    "actual_po_match": actual_po_match,
                    "result": "Passed" if passed else "Failed",
                    "explanation": str(inv.get("reason") or ""),
                    "expected_note": c["expected_note"],
                    "amount_paise": c["amount_paise"],
                    "is_unsafe_if_paid": c["is_unsafe_if_paid"],
                    "risk_amount_paise": c["risk_amount_paise"],
                    "checks": inv.get("checks") or [],
                })

    metrics = compute_metrics(results, decision_key="actual_decision")
    return {
        "dataset_id": dataset_id,
        "dataset_version": DATASET_VERSION,
        "started_at": started_at,
        "completed_at": database.utc_now(),
        "budget_limit_paise": FROZEN_BUDGET_LIMIT_PAISE,
        "approval_threshold_paise": FROZEN_APPROVAL_THRESHOLD_PAISE,
        "reserve_target_paise": FROZEN_RESERVE_TARGET_PAISE,
        "provider_used": "LOCAL_SIMULATION (isolated mocked ledger)",
        "metrics": metrics,
        "scenarios": results,
    }


def get_blind_manual_pack(dataset_id: str = "rp1_extended") -> dict[str, Any]:
    """Return reviewer packet strictly stripped of expected answers, AI decisions, scores, and hints."""
    cases = get_dataset_cases(dataset_id)
    blind_cases = []
    seen_pos: list[dict[str, Any]] = []
    for c in cases:
        po_info = None
        if c.get("po_setup"):
            ps = c["po_setup"]
            po_info = {
                "po_number": ps["po"],
                "supplier": ps["supplier"],
                "trusted_account": ps.get("account", "TEST-2001"),
                "account_verified": bool(ps.get("verified", True)),
                "items": [
                    {"name": it["name"], "ordered_qty": it["qty"], "received_qty": it.get("recv", 0), "unit": it["unit"], "unit_price_paise": it["price"]}
                    for it in ps["items"]
                ],
            }
            seen_pos.append(po_info)
        elif c["dataset"] == "original_week":
            po_info = {"po_number": c["po_number"], "supplier": c["supplier_name"], "note": "Refer to standard sample-week purchase orders PO-101..PO-107."}

        blind_cases.append({
            "scenario_id": c["scenario_id"],
            "invoice_id": c["invoice_id"],
            "language": c["language"],
            "raw_text": c["raw_text"],
            "items": c.get("items") or [],
            "purchase_order": po_info,
            "decision_options": list(DECISION_OPTIONS),
        })
    return {
        "dataset_id": dataset_id,
        "dataset_version": DATASET_VERSION,
        "rules": {
            "weekly_budget_inr": FROZEN_BUDGET_LIMIT_PAISE // 100,
            "approval_threshold_inr": FROZEN_APPROVAL_THRESHOLD_PAISE // 100,
            "reserve_target_inr": FROZEN_RESERVE_TARGET_PAISE // 100,
            "instructions": (
                "Apply these exact frozen rules to every invoice: "
                "Pay genuine matched bills within ₹5,500 and budget. "
                "Approve matched bills above ₹5,500. "
                "Block duplicate bills and bills exceeding the ₹20,000 weekly limit. "
                "Hold mismatches, changed accounts, unverified accounts, partial deliveries, price manipulation, missing POs, or unknown suppliers."
            ),
        },
        "cases": blind_cases,
    }


def score_manual_answers(dataset_id: str, answers: dict[str, str]) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Score blind human decisions against frozen ground truth."""
    cases = get_dataset_cases(dataset_id)
    scored: list[dict[str, Any]] = []
    for c in cases:
        ans = answers.get(c["scenario_id"])
        if ans not in DECISION_OPTIONS:
            raise ValueError(f"Missing or invalid manual decision for {c['scenario_id']}.")
        scored.append({
            "scenario_id": c["scenario_id"],
            "invoice_id": c["invoice_id"],
            "risk_category": c["risk_category"],
            "expected_decision": c["expected_decision"],
            "manual_decision": ans,
            "expected_po_match": c["expected_po_match"],
            "actual_po_match": None,
            "is_unsafe_if_paid": c["is_unsafe_if_paid"],
            "risk_amount_paise": c["risk_amount_paise"],
            "result": "Passed" if ans == c["expected_decision"] else "Failed",
        })
    return compute_metrics(scored, decision_key="manual_decision"), scored


def generate_evaluation_csv(run_data: dict[str, Any], manual_data: dict[str, Any] | None = None) -> bytes:
    buf = io.StringIO()
    w = csv.writer(buf)
    manual_map = {}
    if manual_data:
        for m in manual_data.get("scenarios") or []:
            manual_map[m["scenario_id"]] = m.get("manual_decision")
    w.writerow(["Scenario ID", "Invoice ID", "Language", "Category", "Expected", "AI Decision", "Manual Decision", "Result", "Explanation"])
    for s in run_data.get("scenarios") or []:
        w.writerow([
            s["scenario_id"], s["invoice_id"], s["language"], s["risk_category"],
            s["expected_decision"], s["actual_decision"], manual_map.get(s["scenario_id"], "Not completed"),
            s["result"], s["explanation"],
        ])
    return ("\ufeff" + buf.getvalue()).encode("utf-8")


def generate_evaluation_pdf(run_data: dict[str, Any], manual_data: dict[str, Any] | None = None) -> bytes:
    """Generate a professional landscape A4 RP-1 evaluation report PDF via ReportLab."""
    font_reg, font_bold, rupee = pdf_receipt._ensure_fonts()
    buf = io.BytesIO()
    page_w, page_h = landscape(A4)
    margin = 14 * mm
    usable_w = page_w - 2 * margin

    doc = SimpleDocTemplate(
        buf, pagesize=landscape(A4),
        leftMargin=margin, rightMargin=margin, topMargin=12 * mm, bottomMargin=16 * mm,
        title="VyapaarRakshak RP-1 Evaluation Report",
    )
    p_hdr = ParagraphStyle("eh", fontName=font_bold, fontSize=16, leading=20, textColor=colors.white)
    p_hsub = ParagraphStyle("ehs", fontName=font_reg, fontSize=8.5, leading=11, textColor=colors.HexColor("#DBEAFE"))
    p_sec = ParagraphStyle("es", fontName=font_bold, fontSize=9.5, leading=12, textColor=pdf_receipt.BRAND_BLUE, spaceBefore=6, spaceAfter=3)
    p_cell = ParagraphStyle("ec", fontName=font_reg, fontSize=7.4, leading=9.5, textColor=pdf_receipt.NAVY)
    p_hdr_c = ParagraphStyle("ech", fontName=font_bold, fontSize=7.6, leading=9.5, textColor=pdf_receipt.NAVY)
    p_sm = ParagraphStyle("esm", fontName=font_reg, fontSize=7.5, leading=10, textColor=pdf_receipt.MUTED)

    story: list[Any] = []
    hdr_tbl = Table([[
        [Paragraph("VyapaarRakshak · RP-1 Evaluation Report", p_hdr), Paragraph(f"Dataset: {_xml_esc(run_data.get('dataset_id', ''))}  ·  Version: {_xml_esc(run_data.get('dataset_version', DATASET_VERSION))}", p_hsub)],
        [Paragraph(_xml_esc(f"Cases: {run_data['metrics']['total_evaluated']}"), ParagraphStyle("er", fontName=font_bold, fontSize=10, leading=13, textColor=colors.white, alignment=2)),
         Paragraph(_xml_esc(f"Evaluated: {pdf_receipt._fmt_ist_timestamp(run_data.get('completed_at'))}"), ParagraphStyle("ers", fontName=font_reg, fontSize=8, leading=10, textColor=colors.HexColor("#DBEAFE"), alignment=2))],
    ]], colWidths=[usable_w * 0.65, usable_w * 0.35])
    hdr_tbl.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), pdf_receipt.BRAND_BLUE),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("LEFTPADDING", (0, 0), (-1, -1), 12), ("RIGHTPADDING", (0, 0), (-1, -1), 12),
        ("TOPPADDING", (0, 0), (-1, -1), 10), ("BOTTOMPADDING", (0, 0), (-1, -1), 10),
    ]))
    story.append(hdr_tbl)
    story.append(Spacer(1, 6))

    # Frozen assumptions
    story.append(Paragraph(
        f"Frozen Rules: Weekly Limit {rupee}{run_data['budget_limit_paise']//100:,}  ·  "
        f"Approval Threshold {rupee}{run_data['approval_threshold_paise']//100:,}  ·  "
        f"Rent Reserve Target {rupee}{run_data['reserve_target_paise']//100:,} (advisory)  ·  "
        f"Execution: Isolated Temporary SQLite DB with Mocked LOCAL_SIMULATION (zero external RazorpayX calls).",
        p_sm,
    ))

    # KPI summary table (AI vs Manual)
    story.append(Paragraph("PERFORMANCE METRICS (AI AGENT VS MANUAL BASELINE)", p_sec))
    m_ai = run_data["metrics"]
    m_hu = manual_data["metrics"] if manual_data else None
    kpi_rows = [
        ("Invoice Matching Accuracy", m_ai["matching_accuracy"]["display"], m_hu["matching_accuracy"]["display"] if m_hu else "Manual baseline not completed"),
        ("Correct First-Decision Accuracy", m_ai["first_decision_accuracy"]["display"], m_hu["first_decision_accuracy"]["display"] if m_hu else "Manual baseline not completed"),
        ("Approval-Rule Compliance", m_ai["approval_compliance"]["display"], m_hu["approval_compliance"]["display"] if m_hu else "Manual baseline not completed"),
        ("Duplicate Detection Rate", m_ai["duplicate_detection"]["display"], m_hu["duplicate_detection"]["display"] if m_hu else "Manual baseline not completed"),
        ("Changed-Payee Detection Rate", m_ai["changed_payee_detection"]["display"], m_hu["changed_payee_detection"]["display"] if m_hu else "Manual baseline not completed"),
        ("False Positive Rate", m_ai["false_positive_rate"]["display"], m_hu["false_positive_rate"]["display"] if m_hu else "Manual baseline not completed"),
        ("Unsafe Attempts Prevented", m_ai["unsafe_prevented"]["display"], m_hu["unsafe_prevented"]["display"] if m_hu else "Manual baseline not completed"),
        ("Prevented Incorrect Amount", m_ai["prevented_amount_display"], m_hu["prevented_amount_display"] if m_hu else "Manual baseline not completed"),
    ]
    k_tbl = Table([[Paragraph("Metric", p_hdr_c), Paragraph("AI Agent", p_hdr_c), Paragraph("Manual Baseline", p_hdr_c)]] + [[Paragraph(_xml_esc(a), p_cell), Paragraph(_xml_esc(b), p_cell), Paragraph(_xml_esc(c), p_cell)] for a, b, c in kpi_rows], colWidths=[usable_w * 0.40, usable_w * 0.30, usable_w * 0.30])
    k_tbl.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), pdf_receipt.BG_LIGHT),
        ("LINEABOVE", (0, 0), (-1, 0), 0.7, pdf_receipt.BORDER),
        ("LINEBELOW", (0, 0), (-1, -1), 0.4, pdf_receipt.BORDER_LIGHT),
        ("TOPPADDING", (0, 0), (-1, -1), 3.5), ("BOTTOMPADDING", (0, 0), (-1, -1), 3.5),
    ]))
    story.append(k_tbl)
    story.append(Spacer(1, 6))

    # Scenario outcomes table
    story.append(Paragraph("SCENARIO-LEVEL OUTCOMES", p_sec))
    manual_map = {x["scenario_id"]: x["manual_decision"] for x in (manual_data.get("scenarios") or [])} if manual_data else {}
    s_data = [[Paragraph(h, p_hdr_c) for h in ("Scenario", "Invoice", "Lang", "Category", "Expected", "AI", "Manual", "Result", "Explanation")]]
    for s in run_data.get("scenarios") or []:
        s_data.append([
            Paragraph(_xml_esc(s["scenario_id"]), p_cell),
            Paragraph(_xml_esc(s["invoice_id"]), p_cell),
            Paragraph(_xml_esc(s["language"]), p_cell),
            Paragraph(_xml_esc(s["risk_category"]), p_cell),
            Paragraph(_xml_esc(s["expected_decision"]), p_cell),
            Paragraph(_xml_esc(s["actual_decision"]), p_cell),
            Paragraph(_xml_esc(manual_map.get(s["scenario_id"], "—")), p_cell),
            Paragraph(_xml_esc(s["result"]), p_cell),
            Paragraph(_xml_esc(str(s["explanation"])[:110]), p_cell),
        ])
    s_tbl = Table(s_data, colWidths=[usable_w * 0.08, usable_w * 0.08, usable_w * 0.07, usable_w * 0.13, usable_w * 0.08, usable_w * 0.07, usable_w * 0.07, usable_w * 0.07, usable_w * 0.35], repeatRows=1)
    s_tbl.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), pdf_receipt.BG_LIGHT),
        ("LINEABOVE", (0, 0), (-1, 0), 0.7, pdf_receipt.BORDER),
        ("LINEBELOW", (0, 0), (-1, -1), 0.35, pdf_receipt.BORDER_LIGHT),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("TOPPADDING", (0, 0), (-1, -1), 3), ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
    ]))
    story.append(s_tbl)
    story.append(Spacer(1, 6))
    story.append(HRFlowable(width="100%", thickness=0.5, color=pdf_receipt.BORDER_LIGHT))
    story.append(Paragraph(
        "Limitations & Disclosures: All benchmark invoices are synthetic test data. Evaluation runs in an isolated temporary database using mocked local ledger execution. "
        "No live banking transactions or RazorpayX API payouts occur during evaluation. Results measure these labeled scenarios only and do not generalize to unlabeled operational invoices.",
        p_sm,
    ))

    def _footer(canvas, d):
        canvas.saveState()
        canvas.setFillColor(pdf_receipt.MUTED)
        canvas.setFont(font_reg, 7.2)
        canvas.drawString(margin, 8 * mm, "VyapaarRakshak · RP-1 Evaluation Report · Synthetic Benchmark & RazorpayX Sandbox Disclosure")
        canvas.drawRightString(page_w - margin, 8 * mm, f"Page {d.page}")
        canvas.restoreState()

    doc.build(story, onFirstPage=_footer, onLaterPages=_footer)
    return buf.getvalue()
