"""Automated tests for Predictive Cash-Flow Protection (ADVISORY & PROTECTED modes)."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from fastapi import HTTPException

import app
import database


class CashflowProtectionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.old_db = app.db
        self.addCleanup(setattr, app, "db", self.old_db)
        app.db = Path(self.tmp.name) / "cf_test.sqlite3"
        database.init_db(app.db, backup_dir=Path(self.tmp.name) / "backups")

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

    def _set_budget(self, limit_paise=450000, threshold_paise=550000, reserve_paise=300000, mode="ADVISORY"):
        app.update_budget(
            app.BudgetUpdate(
                limit_paise=limit_paise,
                approval_threshold_paise=threshold_paise,
                reserve_target_paise=reserve_paise,
                reserve_protection_mode=mode,
            )
        )

    def _po_and_grn(self, po_num, amount_paise):
        po = app.create_purchase_order(
            app.PurchaseOrderCreate(
                po_number=po_num,
                supplier_id=self.sup_id,
                items=[app.OrderItemCreate(item_name="Rice", quantity=1, unit="Box", unit_price_paise=amount_paise)],
                is_demo=False,
            )
        )
        po_id = po["purchase_order"]["id"]
        oi_id = po["items"][0]["id"]
        app.create_goods_received(
            app.GoodsReceivedCreate(
                purchase_order_id=po_id,
                grn_number=f"GRN-{po_num}",
                items=[app.GoodsReceivedItemInput(order_item_id=oi_id, received_qty=1, damaged_qty=0)],
                is_demo=False,
            )
        )
        return po_id

    def _submit_inv(self, inv_num, po_num, amount_paise):
        return app.create_invoice(
            app.InvoiceCreate(
                invoice_number=inv_num,
                supplier="Maharashtra Agro Traders",
                po_number=po_num,
                account_ref="TEST-2001",
                amount_paise=amount_paise,
                items=[app.InvoiceItemCreate(item_name="Rice", quantity=1, unit="Box", unit_price_paise=amount_paise, line_total_paise=amount_paise)],
                is_demo=False,
            )
        )["invoice"]

    def test_projection_sufficient_exact_and_shortage_multilingual(self):
        # Sufficient reserve: available 4500, invoice 1000, reserve 3000 -> projected 3500, shortage 0
        bud = {"limit_paise": 450000, "paid_paise": 0, "reserved_paise": 0, "approval_threshold_paise": 550000, "reserve_target_paise": 300000, "reserve_protection_mode": "PROTECTED"}
        p1 = database.compute_cashflow_projection(bud, 100000)
        self.assertEqual(p1["projected_available_paise"], 350000)
        self.assertEqual(p1["projected_shortage_paise"], 0)
        self.assertEqual(p1["safe_to_spend_paise"], 150000)
        self.assertFalse(p1["requires_approval"])

        # Exact boundary: available 4500, invoice 1500, reserve 3000 -> projected 3000, shortage 0
        p2 = database.compute_cashflow_projection(bud, 150000)
        self.assertEqual(p2["projected_available_paise"], 300000)
        self.assertEqual(p2["projected_shortage_paise"], 0)
        self.assertFalse(p2["requires_approval"])

        # Reserve shortage: available 4500, invoice 2000, reserve 3000 -> projected 2500, shortage 500
        p3 = database.compute_cashflow_projection(bud, 200000)
        self.assertEqual(p3["projected_available_paise"], 250000)
        self.assertEqual(p3["projected_shortage_paise"], 50000)
        self.assertTrue(p3["requires_approval"])
        self.assertEqual(p3["approval_reason"], "reserve_protection")
        self.assertIn("₹500", p3["messages"]["en"])
        self.assertIn("₹2,500", p3["messages"]["en"])
        self.assertIn("किराया", p3["messages"]["hi"])
        self.assertIn("भाडे", p3["messages"]["mr"])

    def test_advisory_mode_warns_and_allows_payment(self):
        self._set_budget(limit_paise=450000, threshold_paise=550000, reserve_paise=300000, mode="ADVISORY")
        self._po_and_grn("PO-701", 200000)
        inv = self._submit_inv("INV-701", "PO-701", 200000)
        self.assertEqual(inv["status"], "Paid")
        with database.connection(app.db) as con:
            aud = con.execute("SELECT event_type, reason FROM audit_logs WHERE event_type = 'reserve_warning_advisory'").fetchone()
        self.assertIsNotNone(aud)
        self.assertIn("₹500", aud["reason"])

    def test_protected_mode_requires_ack_and_reject_releases_budget(self):
        self._set_budget(limit_paise=450000, threshold_paise=550000, reserve_paise=300000, mode="PROTECTED")
        self._po_and_grn("PO-702", 200000)
        inv = self._submit_inv("INV-702", "PO-702", 200000)
        self.assertEqual(inv["status"], "Review")
        self.assertEqual(inv["action"], "approve")

        with database.connection(app.db) as con:
            app_row = con.execute("SELECT * FROM approvals WHERE invoice_id = ?", (int(inv["db_id"]),)).fetchone()
            self.assertEqual(app_row["approval_reason"], "reserve_protection")
            self.assertEqual(int(app_row["reserve_shortage_paise"]), 50000)
            bud = database.compute_budget_summary(con, 1)
            self.assertEqual(bud["reserved_paise"], 200000)  # Reserved exactly once

        # Approving without explicit acknowledgement must fail with 400
        with self.assertRaises(HTTPException) as ctx:
            app.decide_approval(int(app_row["id"]), app.ApprovalDecision(decision="approve", acknowledge_reserve_override=False))
        self.assertEqual(ctx.exception.status_code, 400)

        # Approving WITH explicit acknowledgement succeeds and records audit
        res = app.decide_approval(int(app_row["id"]), app.ApprovalDecision(decision="approve", acknowledge_reserve_override=True))
        self.assertEqual(res["invoice"]["status"], "Paid")
        with database.connection(app.db) as con:
            ack_aud = con.execute("SELECT 1 FROM audit_logs WHERE event_type = 'reserve_override_acknowledged'").fetchone()
        self.assertIsNotNone(ack_aud)

        # Rejection releases budget cleanly
        self._set_budget(limit_paise=450000, threshold_paise=550000, reserve_paise=300000, mode="PROTECTED")
        self._po_and_grn("PO-703", 200000)
        inv2 = self._submit_inv("INV-703", "PO-703", 200000)
        self.assertEqual(inv2["status"], "Review")
        with database.connection(app.db) as con:
            app_id2 = con.execute("SELECT id FROM approvals WHERE invoice_id = ?", (int(inv2["db_id"]),)).fetchone()[0]
        app.decide_approval(int(app_id2), app.ApprovalDecision(decision="reject"))
        with database.connection(app.db) as con:
            bud2 = database.compute_budget_summary(con, 1)
            self.assertEqual(bud2["reserved_paise"], 0)

    def test_combined_threshold_and_reserve_protection(self):
        self._set_budget(limit_paise=800000, threshold_paise=550000, reserve_paise=300000, mode="PROTECTED")
        self._po_and_grn("PO-704", 600000)
        inv = self._submit_inv("INV-704", "PO-704", 600000)
        self.assertEqual(inv["status"], "Review")
        with database.connection(app.db) as con:
            app_row = con.execute("SELECT approval_reason, reserve_shortage_paise FROM approvals WHERE invoice_id = ?", (int(inv["db_id"]),)).fetchone()
        self.assertEqual(app_row["approval_reason"], "both")
        self.assertEqual(int(app_row["reserve_shortage_paise"]), 100000)

    def test_insufficient_weekly_budget_blocks_even_in_protected_mode(self):
        self._set_budget(limit_paise=100000, threshold_paise=550000, reserve_paise=300000, mode="PROTECTED")
        self._po_and_grn("PO-705", 200000)
        inv = self._submit_inv("INV-705", "PO-705", 200000)
        self.assertEqual(inv["status"], "Blocked")

    def test_preview_endpoint_matches_backend_math(self):
        self._set_budget(limit_paise=450000, threshold_paise=550000, reserve_paise=300000, mode="PROTECTED")
        res = app.preview_cashflow_impact(amount_paise=200000)
        p = res["projection"]
        self.assertEqual(p["available_paise"], 450000)
        self.assertEqual(p["projected_available_paise"], 250000)
        self.assertEqual(p["projected_shortage_paise"], 50000)
        self.assertEqual(p["safe_to_spend_paise"], 150000)


if __name__ == "__main__":
    unittest.main()
