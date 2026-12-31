"""Tests for Tasks 1-7: Supplier verification, multi-product PO, GRN, and three-way matching."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from fastapi import HTTPException

import app
import database


class ThreeWayAndWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.old_db = app.db
        self.addCleanup(setattr, app, "db", self.old_db)
        app.db = Path(self.tmp.name) / "workflow_test.sqlite3"
        self.backup_dir = Path(self.tmp.name) / "backups"
        database.init_db(app.db, backup_dir=self.backup_dir)

    def _create_verified_supplier(self, name="Maharashtra Agro Traders", acc_ref="TEST-2001"):
        res = app.create_supplier(
            app.SupplierCreate(
                name=name,
                contact_name="Rajesh Deshmukh",
                phone="+91-9876543210",
                email="sales@maharashtraagro.example",
                address="Market Yard, Pune",
                account_ref=acc_ref,
                is_demo=False,
            )
        )
        sup_id = res["supplier"]["id"]
        acc_id = res["account"]["id"]
        # Verify new supplier starts unverified
        self.assertEqual(res["supplier"]["verification_status"], "unverified")
        self.assertEqual(res["account"]["is_trusted"], 0)
        # Owner confirmation MUST fail before independent verification
        with self.assertRaises(HTTPException) as ctx:
            app.confirm_supplier_account_owner(sup_id, acc_id, app.OwnerConfirmRequest(confirmed=True))
        self.assertEqual(ctx.exception.status_code, 409)
        # Step 1: Simulated independent verification
        step1 = app.verify_supplier_account_independent(sup_id, acc_id, app.IndependentVerifyRequest())
        self.assertEqual(step1["account"]["verification_status"], "pending_verification")
        self.assertEqual(step1["account"]["is_trusted"], 0)
        # Step 2: Explicit owner confirmation
        step2 = app.confirm_supplier_account_owner(sup_id, acc_id, app.OwnerConfirmRequest(confirmed=True))
        self.assertEqual(step2["account"]["verification_status"], "verified")
        self.assertEqual(step2["account"]["is_trusted"], 1)
        return sup_id, acc_id

    def test_maharashtra_agro_partial_delivery_and_reevaluation(self):
        sup_id, acc_id = self._create_verified_supplier()

        # Backend rejects tampered totals
        with self.assertRaises(HTTPException):
            app.create_purchase_order(
                app.PurchaseOrderCreate(
                    po_number="PO-BAD",
                    supplier_id=sup_id,
                    trusted_account_id=acc_id,
                    total_paise=99900,
                    items=[
                        app.OrderItemCreate(item_name="Rice", quantity=20, unit="Kilogram", unit_price_paise=5000, line_total_paise=100000)
                    ],
                )
            )

        # Create PO-202: Rice 20kg x 50 = 1000, Sugar 10kg x 40 = 400, Oil 5L x 150 = 750 => 2150
        po_res = app.create_purchase_order(
            app.PurchaseOrderCreate(
                po_number="PO-202",
                supplier_id=sup_id,
                trusted_account_id=acc_id,
                items=[
                    app.OrderItemCreate(item_name="Rice", quantity=20, unit="Kilogram", unit_price_paise=5000),
                    app.OrderItemCreate(item_name="Sugar", quantity=10, unit="Kilogram", unit_price_paise=4000),
                    app.OrderItemCreate(item_name="Oil", quantity=5, unit="Litre", unit_price_paise=15000),
                ],
                is_demo=False,
            )
        )
        po_id = po_res["purchase_order"]["id"]
        self.assertEqual(po_res["purchase_order"]["total_paise"], 215000)
        self.assertEqual(len(po_res["items"]), 3)
        # Normal PO must NOT auto-create GRNs
        self.assertEqual(app.list_goods_received(purchase_order_id=po_id)["goods_received"], [])

        rice_item = next(x for x in po_res["items"] if x["item_name"] == "Rice")
        sugar_item = next(x for x in po_res["items"] if x["item_name"] == "Sugar")
        oil_item = next(x for x in po_res["items"] if x["item_name"] == "Oil")

        # Partial delivery GRN: Rice 20, Sugar 8, Oil 5
        grn1 = app.create_goods_received(
            app.GoodsReceivedCreate(
                purchase_order_id=po_id,
                grn_number="GRN-202-A",
                delivery_date="2026-12-30",
                items=[
                    app.GoodsReceivedItemInput(order_item_id=rice_item["order_item_id"], received_qty=20, damaged_qty=0),
                    app.GoodsReceivedItemInput(order_item_id=sugar_item["order_item_id"], received_qty=8, damaged_qty=0),
                    app.GoodsReceivedItemInput(order_item_id=oil_item["order_item_id"], received_qty=5, damaged_qty=0),
                ],
                is_demo=False,
            )
        )
        self.assertEqual(grn1["po_receipt_status"]["overall_status"], "Partially Received")
        sugar_after_grn1 = next(x for x in grn1["po_receipt_status"]["items"] if x["item_name"] == "Sugar")
        self.assertEqual(sugar_after_grn1["remaining_qty"], 2.0)

        # Submit itemized invoice for full ordered quantities (₹2,150)
        inv = app.create_invoice(
            app.InvoiceCreate(
                invoice_number="INV-202",
                supplier="Maharashtra Agro Traders",
                po_number="PO-202",
                account_ref="TEST-2001",
                items=[
                    app.InvoiceItemCreate(item_name="Rice", quantity=20, unit="kg", unit_price_paise=5000),
                    app.InvoiceItemCreate(item_name="Sugar", quantity=10, unit="kg", unit_price_paise=4000),
                    app.InvoiceItemCreate(item_name="Oil", quantity=5, unit="litres", unit_price_paise=15000),
                ],
                is_demo=False,
            )
        )["invoice"]

        self.assertEqual(inv["status"], "Review")
        self.assertIsNone(inv["action"])  # Must NOT allow owner approval bypass!
        self.assertEqual(inv["three_way_status"], "held")
        report = inv["three_way_report"]
        self.assertEqual(report["excess_billed_paise"], 8000)  # ₹80 excess
        self.assertEqual(len(report["shortages"]), 1)
        self.assertEqual(report["shortages"][0]["item_name"], "Sugar")
        self.assertEqual(report["shortages"][0]["shortage_qty"], 2.0)
        self.assertIn("Partial delivery", inv["reason"])
        self.assertIn("₹80", inv["reason"])
        self.assertEqual(len(app.list_payments(purchase_order_id=po_id)["payments"]), 0)

        # Approval attempt MUST fail while safety checks are unresolved
        with self.assertRaises(HTTPException):
            app.create_approval(app.ApprovalCreate(invoice_id=inv["db_id"]))

        # Record remaining 2 kg of Sugar as a second delivery
        grn2 = app.create_goods_received(
            app.GoodsReceivedCreate(
                purchase_order_id=po_id,
                grn_number="GRN-202-B",
                delivery_date="2026-12-31",
                items=[
                    app.GoodsReceivedItemInput(order_item_id=sugar_item["order_item_id"], received_qty=2, damaged_qty=0),
                ],
                is_demo=False,
            )
        )
        self.assertEqual(grn2["po_receipt_status"]["overall_status"], "Fully Received")

        # Re-evaluate invoice: should now recognize complete delivery and pay ONCE
        reeval = app.reevaluate_invoice(inv["db_id"])["invoice"]
        self.assertEqual(reeval["three_way_status"], "matched")
        self.assertEqual(reeval["status"], "Paid")
        payments = app.list_payments(purchase_order_id=po_id)["payments"]
        self.assertEqual(len(payments), 1)
        self.assertEqual(payments[0]["amount_paise"], 215000)

        # Trying to re-evaluate again must NOT create a duplicate payment
        with self.assertRaises(HTTPException):
            app.reevaluate_invoice(inv["db_id"])
        self.assertEqual(len(app.list_payments(purchase_order_id=po_id)["payments"]), 1)

        # Simulate restart and confirm persistence
        database.init_db(app.db, backup_dir=self.backup_dir)
        po_after = app.get_purchase_order(po_id)
        self.assertEqual(po_after["delivery_status"], "Fully Received")
        self.assertEqual(len(po_after["goods_received"]), 2)
        self.assertEqual(len(app.list_payments(purchase_order_id=po_id)["payments"]), 1)

    def test_decimal_quantities_and_grn_validation_guards(self):
        sup_id, acc_id = self._create_verified_supplier("Sahyadri Spices", "TEST-3001")
        po_res = app.create_purchase_order(
            app.PurchaseOrderCreate(
                po_number="PO-301",
                supplier_id=sup_id,
                trusted_account_id=acc_id,
                items=[
                    app.OrderItemCreate(item_name="Cardamom", quantity=2.5, unit="Kilogram", unit_price_paise=6050),
                ],
                is_demo=False,
            )
        )
        # 2.5 * 60.50 = 151.25 = 15125 paise exactly
        self.assertEqual(po_res["purchase_order"]["total_paise"], 15125)
        po_id = po_res["purchase_order"]["id"]
        oi_id = po_res["items"][0]["order_item_id"]

        # Damaged > received rejected
        with self.assertRaises(HTTPException):
            app.create_goods_received(
                app.GoodsReceivedCreate(
                    purchase_order_id=po_id,
                    grn_number="GRN-BAD-1",
                    items=[app.GoodsReceivedItemInput(order_item_id=oi_id, received_qty=1, damaged_qty=2)],
                )
            )

        # Record 2.0 accepted (0.5 damaged)
        app.create_goods_received(
            app.GoodsReceivedCreate(
                purchase_order_id=po_id,
                grn_number="GRN-301-A",
                items=[app.GoodsReceivedItemInput(order_item_id=oi_id, received_qty=2.5, damaged_qty=0.5)],
            )
        )
        # Duplicate GRN number blocked
        with self.assertRaises(HTTPException):
            app.create_goods_received(
                app.GoodsReceivedCreate(
                    purchase_order_id=po_id,
                    grn_number="GRN-301-A",
                    items=[app.GoodsReceivedItemInput(order_item_id=oi_id, received_qty=0.5, damaged_qty=0)],
                )
            )
        # Cumulative accepted exceeding ordered (2.0 + 1.0 = 3.0 > 2.5) blocked
        with self.assertRaises(HTTPException):
            app.create_goods_received(
                app.GoodsReceivedCreate(
                    purchase_order_id=po_id,
                    grn_number="GRN-301-B",
                    items=[app.GoodsReceivedItemInput(order_item_id=oi_id, received_qty=1.0, damaged_qty=0)],
                )
            )

    def test_unit_price_mismatch_product_mismatch_and_unverified_hold(self):
        # 1. Unverified supplier payment MUST be held
        raw_sup = app.create_supplier(app.SupplierCreate(name="Unverified Co", account_ref="TEST-4001", is_demo=False))
        po_unv = app.create_purchase_order(
            app.PurchaseOrderCreate(
                po_number="PO-401",
                supplier_id=raw_sup["supplier"]["id"],
                trusted_account_id=raw_sup["account"]["id"],
                items=[app.OrderItemCreate(item_name="Wheat", quantity=10, unit="Kilogram", unit_price_paise=3000)],
                is_demo=False,
            )
        )
        app.create_goods_received(
            app.GoodsReceivedCreate(
                purchase_order_id=po_unv["purchase_order"]["id"],
                grn_number="GRN-401",
                items=[app.GoodsReceivedItemInput(order_item_id=po_unv["items"][0]["order_item_id"], received_qty=10)],
            )
        )
        inv_unv = app.create_invoice(
            app.InvoiceCreate(
                invoice_number="INV-401", supplier="Unverified Co", po_number="PO-401", account_ref="TEST-4001",
                items=[app.InvoiceItemCreate(item_name="Wheat", quantity=10, unit="Kilogram", unit_price_paise=3000)],
            )
        )["invoice"]
        self.assertEqual(inv_unv["status"], "Review")
        self.assertIn("unverified", inv_unv["reason"].lower())

        # 2. Wrong unit price & product mismatch on a verified supplier
        sup_id, acc_id = self._create_verified_supplier("Konkan Foods", "TEST-5001")
        po = app.create_purchase_order(
            app.PurchaseOrderCreate(
                po_number="PO-501",
                supplier_id=sup_id,
                trusted_account_id=acc_id,
                items=[
                    app.OrderItemCreate(item_name="Poha", quantity=5, unit="Kilogram", unit_price_paise=4000),
                    app.OrderItemCreate(item_name="Rava", quantity=5, unit="Kilogram", unit_price_paise=4000),
                ],
                is_demo=False,
            )
        )
        for it in po["items"]:
            app.create_goods_received(
                app.GoodsReceivedCreate(
                    purchase_order_id=po["purchase_order"]["id"],
                    grn_number=f"GRN-501-{it['line_no']}",
                    items=[app.GoodsReceivedItemInput(order_item_id=it["order_item_id"], received_qty=5)],
                )
            )
        # Missing invoice items on multi-product PO MUST hold
        inv_no_items = app.create_invoice(
            app.InvoiceCreate(
                invoice_number="INV-500", supplier="Konkan Foods", po_number="PO-501",
                amount_paise=40000, account_ref="TEST-5001", is_demo=False,
            )
        )["invoice"]
        self.assertEqual(inv_no_items["status"], "Review")
        self.assertEqual(inv_no_items["three_way_status"], "incomplete")

        # Wrong unit price (₹45 vs ₹40) + unknown product
        inv_bad = app.create_invoice(
            app.InvoiceCreate(
                invoice_number="INV-501", supplier="Konkan Foods", po_number="PO-501",
                amount_paise=40000, account_ref="TEST-5001",
                items=[
                    app.InvoiceItemCreate(item_name="Poha", quantity=5, unit="Kilogram", unit_price_paise=4500),
                    app.InvoiceItemCreate(item_name="Unknown Item", quantity=5, unit="Kilogram", unit_price_paise=3500),
                ],
                is_demo=False,
            )
        )["invoice"]
        self.assertEqual(inv_bad["status"], "Review")
        self.assertEqual(inv_bad["three_way_status"], "held")
        self.assertIn("Unit price mismatch", inv_bad["reason"])
        self.assertIn("Product mismatch", inv_bad["reason"])
        self.assertEqual(len(app.list_payments(purchase_order_id=po["purchase_order"]["id"])["payments"]), 0)


if __name__ == "__main__":
    unittest.main()
