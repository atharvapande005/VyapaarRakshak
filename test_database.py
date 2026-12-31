"""Comprehensive relational database, migration, security, and CRUD API tests for VyapaarRakshak."""
from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from fastapi import HTTPException

import app
import database


REQUIRED_TABLES = {
    "users",
    "shops",
    "suppliers",
    "supplier_accounts",
    "purchase_orders",
    "order_items",
    "goods_received",
    "invoices",
    "invoice_items",
    "payments",
    "budgets",
    "approvals",
    "audit_logs",
}


class RelationalDatabaseTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.old_db = app.db
        self.addCleanup(setattr, app, "db", self.old_db)
        app.db = Path(self.tmp.name) / "test.sqlite3"
        self.backup_dir = Path(self.tmp.name) / "backups"
        database.init_db(app.db, backup_dir=self.backup_dir)

    def test_all_13_tables_and_indexes_exist(self):
        with database.connection(app.db) as con:
            tables = {
                r[0]
                for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            }
            self.assertTrue(REQUIRED_TABLES.issubset(tables), f"Missing tables: {REQUIRED_TABLES - tables}")
            self.assertEqual(con.execute("PRAGMA foreign_key_check").fetchall(), [])
            self.assertEqual(con.execute("PRAGMA integrity_check").fetchone()[0], "ok")

            indexes = {
                r[0]
                for r in con.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()
            }
            for expected in (
                "idx_payments_unique_active_po",
                "idx_payments_unique_active_invoice",
                "idx_supplier_accounts_primary",
                "idx_budgets_active_weekly",
                "idx_approvals_unique_pending_invoice",
                "idx_audit_logs_shop_created",
            ):
                self.assertIn(expected, indexes)

    def test_monetary_amounts_stored_as_integer_paise(self):
        with database.connection(app.db) as con:
            po = con.execute("SELECT total_paise FROM purchase_orders WHERE po_number = 'PO-101'").fetchone()
            self.assertEqual(po["total_paise"], 500000)
            self.assertIs(type(po["total_paise"]), int)

            bud = con.execute("SELECT limit_paise, approval_threshold_paise, reserve_target_paise FROM budgets WHERE is_active = 1").fetchone()
            self.assertEqual(bud["limit_paise"], 2000000)
            self.assertEqual(bud["approval_threshold_paise"], 550000)
            self.assertEqual(bud["reserve_target_paise"], 300000)

            s = app.desk({})["state"]
            s = app.desk({"op": "submit", "version": s["version"], "raw": app.week[0]})["state"]
            self.assertEqual(s["rows"][0]["amount_paise"], 500000)
            self.assertEqual(s["ledger"][0]["amount_paise"], 500000)
            inv_row = con.execute("SELECT amount_paise FROM invoices LIMIT 1").fetchone()
            pay_row = con.execute("SELECT amount_paise FROM payments LIMIT 1").fetchone()
            self.assertIs(type(inv_row["amount_paise"]), int)
            self.assertEqual(inv_row["amount_paise"], 500000)
            self.assertIs(type(pay_row["amount_paise"]), int)
            self.assertEqual(pay_row["amount_paise"], 500000)

    def test_foreign_keys_and_db_level_duplicate_payment_guard(self):
        with database.connection(app.db) as con:
            with self.assertRaises(sqlite3.IntegrityError):
                con.execute(
                    """
                    INSERT INTO purchase_orders (shop_id, supplier_id, trusted_account_id, po_number, total_paise)
                    VALUES (9999, 9999, 9999, 'PO-ORPHAN', 10000)
                    """
                )

        # Pay PO-101 once through desk
        s = app.desk({})["state"]
        app.desk({"op": "submit", "version": s["version"], "raw": app.week[0]})

        # Attempt direct DB-level duplicate payment on the same PO
        with database.connection(app.db) as con:
            existing = con.execute("SELECT * FROM payments LIMIT 1").fetchone()
            inv2_id = int(
                con.execute(
                    """
                    INSERT INTO invoices (
                        shop_id, supplier_id, purchase_order_id,
                        invoice_number, canonical_invoice_number,
                        supplier_name_raw, po_number_raw, claimed_account_ref,
                        amount_paise, day_label, status, reason, raw_text, is_demo
                    ) VALUES (?, ?, ?, 'INV-DUP', 'INVDUP', 'SHREE TRADERS', 'PO-101', 'TEST-1001',
                              500000, 'Manual', 'Review', 'test', 'raw', 0)
                    """,
                    (existing["shop_id"], existing["supplier_id"], existing["purchase_order_id"]),
                ).lastrowid
            )
            with self.assertRaises(sqlite3.IntegrityError):
                con.execute(
                    """
                    INSERT INTO payments (
                        shop_id, invoice_id, purchase_order_id, supplier_id, trusted_account_id,
                        payment_ref, amount_paise, account_ref_snapshot, status, is_demo
                    ) VALUES (?, ?, ?, ?, ?, 'SIM-9999', 500000, 'TEST-1001', 'simulated_paid', 0)
                    """,
                    (
                        existing["shop_id"],
                        inv2_id,
                        existing["purchase_order_id"],
                        existing["supplier_id"],
                        existing["trusted_account_id"],
                    ),
                )

    def test_legacy_backup_migration_and_idempotency(self):
        legacy_path = Path(self.tmp.name) / "legacy.sqlite3"
        legacy_backups = Path(self.tmp.name) / "legacy_backups"
        legacy_blob = {
            "limit": 20000,
            "ledger": [
                {"ref": "SIM-0001", "amount": 5000, "po": "PO-101", "account": "TEST-1001"},
            ],
            "rows": [
                {
                    "id": "INV-001",
                    "supplier": "SHREE TRADERS",
                    "po": "PO-101",
                    "amount": 5000,
                    "account": "TEST-1001",
                    "errors": [],
                    "suggestions": [],
                    "raw": app.week[0],
                    "day": "Mon",
                    "status": "Paid",
                    "reason": "Matched PO-101 and trusted TEST-1001. Receipt SIM-0001.",
                    "action": None,
                },
                {
                    "id": "INV-005",
                    "supplier": "SHREE TRADERS",
                    "po": "PO-105",
                    "amount": 6000,
                    "account": "TEST-1001",
                    "errors": [],
                    "suggestions": [],
                    "raw": app.week[5],
                    "day": "Fri",
                    "status": "Review",
                    "reason": "Above ₹5,500. Budget reserved pending owner approval.",
                    "action": "approve",
                },
            ],
            "log": [
                ["2026-12-30T10:00:00+00:00", "Mon", "INV-001", 5000, "Paid", "Matched PO-101 and trusted TEST-1001. Receipt SIM-0001."],
                ["2026-12-30T10:05:00+00:00", "Fri", "INV-005", 6000, "Review", "Above ₹5,500. Budget reserved pending owner approval."],
            ],
            "baseline": {"answers": ["Pay"] * 8, "score": 3, "caught": 0},
            "version": "legacyver123",
        }
        con = sqlite3.connect(str(legacy_path))
        con.execute("CREATE TABLE shop (id integer primary key, data text)")
        con.execute("INSERT INTO shop VALUES (1, ?)", (json.dumps(legacy_blob),))
        con.commit()
        con.close()

        r1 = database.init_db(legacy_path, backup_dir=legacy_backups)
        self.assertIsNotNone(r1["backup_path"])
        self.assertTrue(Path(r1["backup_path"]).exists())
        self.assertEqual(r1["migration_stats"]["v2"]["invoices"], 2)
        self.assertEqual(r1["migration_stats"]["v2"]["payments"], 1)
        self.assertEqual(r1["migration_stats"]["v2"]["approvals"], 1)
        self.assertEqual(r1["migration_stats"]["v2"]["audit_logs"], 2)

        # Running init_db again must be a no-op with zero duplicates.
        r2 = database.init_db(legacy_path, backup_dir=legacy_backups)
        self.assertIsNone(r2["backup_path"])
        with database.connection(legacy_path) as check:
            self.assertEqual(check.execute("SELECT COUNT(*) FROM invoices").fetchone()[0], 2)
            self.assertEqual(check.execute("SELECT COUNT(*) FROM payments").fetchone()[0], 1)
            self.assertEqual(check.execute("SELECT COUNT(*) FROM approvals").fetchone()[0], 1)
            self.assertEqual(check.execute("SELECT COUNT(*) FROM suppliers").fetchone()[0], 4)
            self.assertEqual(check.execute("SELECT COUNT(*) FROM purchase_orders").fetchone()[0], 9)
            self.assertEqual(check.execute("SELECT version FROM app_state").fetchone()[0], "legacyver123")
            # Legacy invoices are marked is_demo=0 so reset won't destroy them
            self.assertEqual(check.execute("SELECT COUNT(*) FROM invoices WHERE is_demo = 0").fetchone()[0], 2)

    def test_full_crud_apis_and_persistence_across_restart(self):
        # 1. Suppliers CRUD
        created_sup = app.create_supplier(
            app.SupplierCreate(
                name="Bharat Grains",
                account_ref="TEST-2001",
                contact_name="Vikram Mehta",
                phone="+91-9000012345",
                is_demo=False,
            )
        )
        sup_id = created_sup["supplier"]["id"]
        acc_id = created_sup["account"]["id"]
        self.assertEqual(created_sup["account"]["account_ref"], "TEST-2001")
        # New suppliers & accounts MUST start unverified and untrusted.
        self.assertEqual(created_sup["supplier"]["verification_status"], "unverified")
        self.assertEqual(created_sup["account"]["is_trusted"], 0)
        # Explicit two-step verification before trusted payments.
        app.verify_supplier_account_independent(sup_id, acc_id, app.IndependentVerifyRequest())
        app.confirm_supplier_account_owner(sup_id, acc_id, app.OwnerConfirmRequest(confirmed=True))

        # Duplicate supplier name blocked
        with self.assertRaises(HTTPException) as ctx:
            app.create_supplier(app.SupplierCreate(name="bharat grains", is_demo=False))
        self.assertEqual(ctx.exception.status_code, 409)

        updated_sup = app.update_supplier(sup_id, app.SupplierUpdate(phone="+91-9111111111"))
        self.assertEqual(updated_sup["supplier"]["phone"], "+91-9111111111")

        # 2. Purchase order & items CRUD
        po_res = app.create_purchase_order(
            app.PurchaseOrderCreate(
                po_number="PO-201",
                supplier_id=sup_id,
                trusted_account_id=acc_id,
                total_paise=420000,
                items=[
                    app.OrderItemCreate(
                        item_name="Organic Dal",
                        quantity=20,
                        unit="kg",
                        unit_price_paise=21000,
                    )
                ],
                is_demo=False,
            )
        )
        po_id = po_res["purchase_order"]["id"]
        self.assertEqual(po_res["purchase_order"]["total_paise"], 420000)

        # Safe delete supplier fails because PO references it
        with self.assertRaises(HTTPException) as ctx:
            app.delete_supplier(sup_id)
        self.assertEqual(ctx.exception.status_code, 409)

        item_res = app.create_order_item(
            po_id,
            app.OrderItemCreate(
                item_name="Jaggery Blocks",
                quantity=5,
                unit="kg",
                unit_price_paise=16000,
                sync_total=True,
                is_demo=False,
            ),
        )
        item_id = item_res["item"]["id"]
        self.assertEqual(app.get_purchase_order(po_id)["purchase_order"]["total_paise"], 500000)

        app.update_order_item(item_id, app.OrderItemUpdate(quantity=5, unit_price_paise=16000, item_name="Organic Jaggery"))
        # Verify goods received CRUD
        grn_res = app.create_goods_received(
            app.GoodsReceivedCreate(
                purchase_order_id=po_id,
                order_item_id=item_id,
                grn_number="GRN-201",
                received_qty=5,
                condition="accepted",
                is_demo=False,
            )
        )
        grn_id = grn_res["goods_received"]["id"]
        app.update_goods_received(grn_id, app.GoodsReceivedUpdate(condition="partial", received_qty=4))
        self.assertEqual(app.list_goods_received(purchase_order_id=po_id)["goods_received"][0]["received_qty"], 4)

        # 3. Budget CRUD & overspending protection
        bud = app.get_budget()["budget"]
        self.assertEqual(bud["limit_paise"], 2000000)
        app.update_budget(app.BudgetUpdate(limit_paise=1000000, approval_threshold_paise=450000, reserve_target_paise=200000))

        # 4. Invoice with changed account MUST NOT overwrite trusted account
        bad_inv = app.create_invoice(
            app.InvoiceCreate(
                invoice_number="INV-201",
                supplier="Bharat Grains",
                po_number="PO-201",
                amount_paise=500000,
                account_ref="TEST-HACK",
                is_demo=False,
            )
        )["invoice"]
        self.assertEqual(bad_inv["status"], "Review")
        self.assertIn("Changed payee.", bad_inv["reason"])
        accounts = app.list_supplier_accounts(sup_id)["accounts"]
        self.assertEqual(len(accounts), 1)
        self.assertEqual(accounts[0]["account_ref"], "TEST-2001")

        # Record remaining goods received for Organic Dal (Organic Jaggery already has 5 kg accepted in GRN-201)
        dal_item_id = next(x["id"] for x in app.get_purchase_order(po_id)["items"] if x["item_name"] == "Organic Dal")
        app.create_goods_received(
            app.GoodsReceivedCreate(
                purchase_order_id=po_id,
                grn_number="GRN-201-DAL",
                items=[app.GoodsReceivedItemInput(order_item_id=dal_item_id, received_qty=20, damaged_qty=0)],
                is_demo=False,
            )
        )

        # 5. Valid itemized invoice above new threshold (₹4,500) reserves budget & creates pending approval
        good_inv = app.create_invoice(
            app.InvoiceCreate(
                invoice_number="INV-202",
                supplier="Bharat Grains",
                po_number="PO-201",
                amount_paise=500000,
                account_ref="TEST-2001",
                items=[
                    app.InvoiceItemCreate(item_name="Organic Dal", quantity=20, unit="kg", unit_price_paise=21000),
                    app.InvoiceItemCreate(item_name="Organic Jaggery", quantity=5, unit="kg", unit_price_paise=16000),
                ],
                is_demo=False,
            )
        )["invoice"]
        self.assertEqual(good_inv["status"], "Review")
        self.assertEqual(good_inv["action"], "approve")

        pending = app.list_approvals(status="pending")["approvals"]
        self.assertEqual(len(pending), 1)
        approval_id = pending[0]["id"]

        # Cannot lower budget below reserved spending (₹5,000)
        with self.assertRaises(HTTPException) as ctx:
            app.update_budget(app.BudgetUpdate(limit_paise=400000))
        self.assertEqual(ctx.exception.status_code, 400)

        # Approve creates payment in simulated ledger
        decided = app.decide_approval(approval_id, app.ApprovalDecision(decision="approve", note="Verified bill"))
        self.assertEqual(decided["invoice"]["status"], "Paid")
        self.assertEqual(len(app.list_payments(include_demo=False)["payments"]), 1)

        # Cannot delete or modify paid invoice or paid PO
        with self.assertRaises(HTTPException):
            app.delete_invoice(good_inv["db_id"])
        with self.assertRaises(HTTPException):
            app.delete_purchase_order(po_id)
        with self.assertRaises(HTTPException):
            app.update_order_item(item_id, app.OrderItemUpdate(item_name="Tampered"))

        # Demo reset must NOT wipe user-created records (is_demo=0)
        s = app.desk({})["state"]
        app.desk({"op": "submit", "version": s["version"], "raw": app.week[1]})
        s = app.desk({})["state"]
        app.desk({"op": "reset", "version": s["version"]})
        self.assertEqual(len(app.list_payments(include_demo=False)["payments"]), 1)
        self.assertEqual(len(app.list_invoices(include_demo=False)["invoices"]), 2)

        # Simulate restart: re-run init_db() and confirm everything persists
        database.init_db(app.db, backup_dir=self.backup_dir)
        self.assertEqual(app.get_budget()["budget"]["limit_paise"], 1000000)
        self.assertEqual(app.get_supplier(sup_id)["supplier"]["phone"], "+91-9111111111")
        self.assertEqual(len(app.list_payments(include_demo=False)["payments"]), 1)
        self.assertGreater(len(app.list_audit_logs()["audit_logs"]), 5)

        # Deleting a demo supplier must NOT resurrect on next init_db()
        sup_sai = next(x for x in app.list_suppliers()["suppliers"] if x["name"] == "Sai Enterprises")
        # Create a fresh deletable supplier without POs
        temp_sup = app.create_supplier(app.SupplierCreate(name="Temp Demo Sup", is_demo=True))["supplier"]
        app.delete_supplier(temp_sup["id"])
        database.init_db(app.db, backup_dir=self.backup_dir)
        names = [x["name"] for x in app.list_suppliers()["suppliers"]]
        self.assertNotIn("Temp Demo Sup", names)
        self.assertIn("Sai Enterprises", names)
        self.assertIsNotNone(sup_sai)


if __name__ == "__main__":
    unittest.main()
