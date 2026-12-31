"""Comprehensive tests covering all 17 structured extraction, Gemini fallback, correction & 3-way scenarios.

Uses temporary SQLite databases and protected upload directories so production shop.sqlite3 is never modified.
Note: Live Gemini API calls are NOT made in automated tests; Gemini SDK/unavailable paths are verified cleanly.
"""
from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi import HTTPException
from PIL import Image

import app
import database
import reader


class StructuredExtractionAndCorrectionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.old_db = app.db
        self.old_uploads = app.uploads_dir
        self.addCleanup(setattr, app, "db", self.old_db)
        self.addCleanup(setattr, app, "uploads_dir", self.old_uploads)
        app.db = Path(self.tmp.name) / "extract_test.sqlite3"
        app.uploads_dir = Path(self.tmp.name) / "protected_uploads"
        database.init_db(app.db, backup_dir=Path(self.tmp.name) / "backups")

        # Create verified supplier Maharashtra Agro Traders & PO-202
        s = app.create_supplier(
            app.SupplierCreate(
                name="Maharashtra Agro Traders",
                contact_name="Rajesh Deshmukh",
                phone="+91-9876543210",
                account_ref="TEST-2001",
                is_demo=False,
            )
        )
        self.sup_id = s["supplier"]["id"]
        self.acc_id = s["account"]["id"]
        app.verify_supplier_account_independent(self.sup_id, self.acc_id, app.IndependentVerifyRequest())
        app.confirm_supplier_account_owner(self.sup_id, self.acc_id, app.OwnerConfirmRequest(confirmed=True))

        po = app.create_purchase_order(
            app.PurchaseOrderCreate(
                po_number="PO-202",
                supplier_id=self.sup_id,
                trusted_account_id=self.acc_id,
                items=[
                    app.OrderItemCreate(item_name="Rice", quantity=20, unit="Kilogram", unit_price_paise=5000),
                    app.OrderItemCreate(item_name="Sugar", quantity=10, unit="Kilogram", unit_price_paise=4000),
                    app.OrderItemCreate(item_name="Oil", quantity=5, unit="Litre", unit_price_paise=15000),
                ],
                is_demo=False,
            )
        )
        self.po_id = po["purchase_order"]["id"]
        self.po_items = {it["item_name"]: it for it in po["items"]}

    def _record_full_grn(self, grn_num="GRN-202-FULL"):
        app.create_goods_received(
            app.GoodsReceivedCreate(
                purchase_order_id=self.po_id,
                grn_number=grn_num,
                items=[
                    app.GoodsReceivedItemInput(order_item_id=self.po_items["Rice"]["order_item_id"], received_qty=20),
                    app.GoodsReceivedItemInput(order_item_id=self.po_items["Sugar"]["order_item_id"], received_qty=10),
                    app.GoodsReceivedItemInput(order_item_id=self.po_items["Oil"]["order_item_id"], received_qty=5),
                ],
                is_demo=False,
            )
        )

    def _submit_from_text(self, text: str, inv_num_fallback=None):
        res = reader.extract_structured_invoice(text.encode("utf-8"), filename="bill.txt", use_gemini=False)
        ex = res["extracted"]
        calc = res["calculated"]
        items = [
            app.InvoiceItemCreate(
                item_name=it["product_name"],
                quantity=it["quantity"],
                unit=it["unit"] or "Other",
                unit_price_paise=it["unit_price_paise"],
                line_total_paise=it["extracted_line_total_paise"] if it["extracted_line_total_paise"] is not None else it["calculated_line_total_paise"],
            )
            for it in calc["items"]
            if it["product_name"] and it["quantity"] and it["unit_price_paise"] is not None
        ]
        # Store doc record so newly uploaded invariant applies
        app.uploads_dir.mkdir(parents=True, exist_ok=True)
        fname = f"{ex.get('invoice_number') or 'doc'}_{len(list(app.uploads_dir.iterdir()))}.txt"
        (app.uploads_dir / fname).write_text(text, encoding="utf-8")
        with database.transaction(app.db) as con:
            _, shop_id = database.get_default_context(con)
            doc_id = int(
                con.execute(
                    """
                    INSERT INTO invoice_documents (
                        shop_id, original_filename, stored_filename, mime_type, size_bytes,
                        sha256, page_count, extraction_method, extracted_json, calculated_json,
                        uncertain_fields_json, warnings_json, consent_given, is_demo
                    ) VALUES (?, 'bill.txt', ?, 'text/plain', ?, 'abc', 1, ?, ?, ?, ?, ?, 0, 0)
                    """,
                    (
                        shop_id, fname, len(text.encode("utf-8")), res["extraction_method"],
                        json.dumps(ex), json.dumps(calc), json.dumps(res["uncertain_fields"]), json.dumps(res["warnings"]),
                    ),
                ).lastrowid
            )
        grand = calc["extracted_grand_total_paise"] if calc["extracted_grand_total_paise"] is not None else (calc["calculated_grand_total_paise"] or 0)
        return res, app.create_invoice(
            app.InvoiceCreate(
                invoice_number=ex.get("invoice_number") or inv_num_fallback,
                supplier=ex.get("supplier_name"),
                po_number=ex.get("purchase_order_number"),
                invoice_date=ex.get("invoice_date"),
                account_ref=ex.get("payment_account"),
                amount_paise=grand,
                subtotal_paise=calc["subtotal_paise"],
                tax_paise=calc["tax_paise"],
                discount_paise=calc["discount_paise"],
                document_id=doc_id,
                extraction_method=res["extraction_method"],
                extracted_json=ex,
                calculated_json=calc,
                uncertain_fields=res["uncertain_fields"],
                items=items,
                is_demo=False,
            )
        )["invoice"]

    def _standard_bill(self, *, inv="INV-202", sup="Maharashtra Agro Traders", po="PO-202", acc="TEST-2001", total=2150, rice_price=50):
        return (
            f"Invoice Number: {inv}\n"
            f"Supplier Name: {sup}\n"
            f"Purchase Order: {po}\n"
            f"Invoice Date: 2026-12-30\n"
            f"Payment Account: {acc}\n"
            f"Rice | 20 | Kilogram | {rice_price} | {20 * rice_price}\n"
            f"Sugar | 10 | Kilogram | 40 | 400\n"
            f"Oil | 5 | Litre | 150 | 750\n"
            f"Subtotal: {20 * rice_price + 400 + 750}\n"
            f"Tax: 0\n"
            f"Discount: 0\n"
            f"Grand Total: {total}\n"
        )

    def test_01_correct_multi_product_invoice(self):
        self._record_full_grn()
        _, inv = self._submit_from_text(self._standard_bill())
        self.assertEqual(inv["status"], "Paid")
        self.assertEqual(inv["final_decision_label"], "Payment completed")
        self.assertEqual(len(inv["checks"]), 8)
        self.assertTrue(all(c["status"] == "Passed" for c in inv["checks"]))

    def test_02_and_17_duplicate_invoice_and_duplicate_payment(self):
        self._record_full_grn()
        self._submit_from_text(self._standard_bill())
        _, dup = self._submit_from_text(self._standard_bill())
        self.assertEqual(dup["status"], "Blocked")
        self.assertEqual(dup["final_decision_label"], "Payment blocked")
        self.assertEqual(len(app.list_payments(purchase_order_id=self.po_id)["payments"]), 1)

    def test_03_incorrect_amount(self):
        self._record_full_grn()
        _, inv = self._submit_from_text(self._standard_bill(total=2250))
        self.assertEqual(inv["status"], "Review")
        self.assertEqual(inv["final_decision_label"], "Payment held")

    def test_04_changed_payment_account(self):
        self._record_full_grn()
        _, inv = self._submit_from_text(self._standard_bill(acc="TEST-9999"))
        self.assertEqual(inv["status"], "Review")
        self.assertIn("Changed payee", inv["reason"])
        # Trusted account must NEVER be overwritten
        accs = app.list_supplier_accounts(self.sup_id)["accounts"]
        self.assertEqual(accs[0]["account_ref"], "TEST-2001")

    def test_05_partial_product_delivery(self):
        app.create_goods_received(
            app.GoodsReceivedCreate(
                purchase_order_id=self.po_id,
                grn_number="GRN-PART",
                items=[
                    app.GoodsReceivedItemInput(order_item_id=self.po_items["Rice"]["order_item_id"], received_qty=20),
                    app.GoodsReceivedItemInput(order_item_id=self.po_items["Sugar"]["order_item_id"], received_qty=8),
                    app.GoodsReceivedItemInput(order_item_id=self.po_items["Oil"]["order_item_id"], received_qty=5),
                ],
                is_demo=False,
            )
        )
        _, inv = self._submit_from_text(self._standard_bill())
        self.assertEqual(inv["status"], "Review")
        self.assertEqual(inv["three_way_report"]["excess_billed_paise"], 8000)

    def test_06_wrong_unit_price(self):
        self._record_full_grn()
        _, inv = self._submit_from_text(self._standard_bill(rice_price=55, total=2250))
        self.assertEqual(inv["status"], "Review")
        self.assertEqual(inv["final_decision_label"], "Payment held")

    def test_07_missing_po(self):
        self._record_full_grn()
        _, inv = self._submit_from_text(self._standard_bill(po=""))
        self.assertEqual(inv["status"], "Review")
        self.assertIn("purchase_order_number", inv["uncertain_fields"])

    def test_08_unknown_supplier(self):
        self._record_full_grn()
        _, inv = self._submit_from_text(self._standard_bill(sup="Unknown Vendor Pvt Ltd"))
        self.assertEqual(inv["status"], "Review")

    def test_09_missing_invoice_items_never_downgraded(self):
        self._record_full_grn()
        text = "Invoice Number: INV-209\nSupplier Name: Maharashtra Agro Traders\nPurchase Order: PO-202\nPayment Account: TEST-2001\nGrand Total: 2150\n"
        _, inv = self._submit_from_text(text)
        self.assertEqual(inv["status"], "Review")
        self.assertEqual(inv["three_way_status"], "incomplete")
        self.assertIn("Missing invoice line items", inv["reason"])

    def test_10_incorrect_grand_total_flagged(self):
        text = (
            "Invoice Number: INV-210\nSupplier Name: Maharashtra Agro Traders\nPurchase Order: PO-202\n"
            "Payment Account: TEST-2001\n"
            "Rice | 20 | Kilogram | 50 | 1000\n"
            "Sugar | 10 | Kilogram | 40 | 400\n"
            "Oil | 5 | Litre | 150 | 750\n"
            "Grand Total: 9999\n"
        )
        res, _ = self._submit_from_text(text)
        self.assertFalse(res["calculated"]["totals_consistent"])
        self.assertEqual(res["calculated"]["calculated_grand_total_paise"], 215000)
        self.assertEqual(res["calculated"]["extracted_grand_total_paise"], 999900)
        self.assertTrue(any("Grand total mismatch" in w for w in res["warnings"]))

    def test_11_hindi_invoice_parsing(self):
        text = (
            "बिल संख्या: INV-२११\n"
            "आपूर्तिकर्ता: Maharashtra Agro Traders\n"
            "खरीद आदेश: PO-२०२\n"
            "खाता: TEST-२००१\n"
            "Rice | २० | किलो | ५० | १०००\n"
            "कुल राशि: १०००\n"
        )
        res = reader.extract_structured_invoice(text.encode("utf-8"), filename="hindi.txt", use_gemini=False)
        self.assertEqual(res["extracted"]["invoice_number"], "INV-211")
        self.assertEqual(res["extracted"]["purchase_order_number"], "PO-202")
        self.assertEqual(res["extracted"]["payment_account"], "TEST-2001")
        self.assertEqual(res["extracted"]["items"][0]["unit"], "Kilogram")
        self.assertEqual(res["extracted"]["items"][0]["quantity"], 20.0)

    def test_12_marathi_invoice_parsing(self):
        text = (
            "बिल क्रमांक: INV-२१२\n"
            "पुरवठादार: Maharashtra Agro Traders\n"
            "खरेदी आदेश: PO-२०२\n"
            "खाते: TEST-२००१\n"
            "Oil | ५ | लिटर | १५० | ७५०\n"
            "एकूण रक्कम: ७५०\n"
        )
        res = reader.extract_structured_invoice(text.encode("utf-8"), filename="marathi.txt", use_gemini=False)
        self.assertEqual(res["extracted"]["invoice_number"], "INV-212")
        self.assertEqual(res["extracted"]["items"][0]["unit"], "Litre")
        self.assertEqual(res["extracted"]["grand_total"], 750.0)

    def test_13_blurred_or_unreadable_image_warning(self):
        # Create a blank/uniform 300x300 PNG (simulates unreadable/blurry scan)
        im = Image.new("RGB", (300, 300), color=(240, 240, 240))
        buf = io.BytesIO()
        im.save(buf, format="PNG")
        warn = reader._image_blur_warning(buf.getvalue())
        self.assertIsNotNone(warn)
        self.assertIn("blurred", warn.lower())

    def test_14_gemini_unavailable_graceful_error(self):
        with patch.dict(os.environ, {"GEMINI_API_KEY": ""}, clear=False):
            with self.assertRaises(HTTPException) as ctx:
                reader.extract_structured_with_gemini(b"sample", "text/plain")
            self.assertEqual(ctx.exception.status_code, 422)
            self.assertIn("not configured", ctx.exception.detail.lower())

    def test_15_controlled_correction_workflow(self):
        self._record_full_grn()
        _, inv = self._submit_from_text(self._standard_bill(acc="TEST-9999"))
        self.assertEqual(inv["status"], "Review")
        res = app.correct_invoice(
            inv["db_id"],
            app.InvoiceCorrectionRequest(
                corrections=[
                    app.InvoiceCorrectionField(
                        field_name="payment_account",
                        new_value="TEST-2001",
                        reason="Verified typo against original PDF bill.",
                    )
                ]
            ),
        )
        self.assertTrue(res["sensitive_change"])
        self.assertEqual(res["invoice"]["status"], "Paid")
        hist = app.list_invoice_corrections(inv["db_id"])["corrections"]
        self.assertEqual(len(hist), 1)
        self.assertEqual(hist[0]["original_value"], "TEST-9999")
        self.assertEqual(hist[0]["corrected_value"], "TEST-2001")
        self.assertEqual(hist[0]["is_sensitive"], 1)

    def test_16_budget_exceeded_blocked(self):
        self._record_full_grn()
        app.update_budget(app.BudgetUpdate(limit_paise=100000))  # ₹1,000 limit vs ₹2,150 bill
        _, inv = self._submit_from_text(self._standard_bill())
        self.assertEqual(inv["status"], "Blocked")
        self.assertEqual(inv["final_decision_label"], "Payment blocked")
        self.assertTrue(any(c["name"] == "Budget Validation" and c["status"] == "Failed" for c in inv["checks"]))


if __name__ == "__main__":
    unittest.main()
