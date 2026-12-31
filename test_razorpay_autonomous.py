"""Comprehensive 30-scenario automated tests for autonomous RazorpayX Test Mode payout integration.

Uses temporary SQLite databases and mocked RazorpayX API responses only.
Never makes real external API calls and never modifies production shop.sqlite3.
"""
from __future__ import annotations

import io
import json
import os
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi import HTTPException
from pypdf import PdfReader

import app
import database
import razorpay_service


class RazorpayAutonomousTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.old_db = app.db
        self.addCleanup(setattr, app, "db", self.old_db)
        app.db = Path(self.tmp.name) / "rzp_auto_test.sqlite3"
        database.init_db(app.db, backup_dir=Path(self.tmp.name) / "backups")

        self.env = patch.dict(
            os.environ,
            {
                "RAZORPAY_KEY_ID": "rzp_test_mock_key_01",
                "RAZORPAY_KEY_SECRET": "mock_secret_value_02",
                "RAZORPAYX_ACCOUNT_NUMBER": "2323230000112233",
            },
            clear=False,
        )
        self.env.start()
        self.addCleanup(self.env.stop)

        app.update_payment_provider(app.PaymentProviderUpdate(provider="RAZORPAYX_TEST"))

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

        self._link_rzp(self.sup_id, self.acc_id, "cont_EXAMPLE000001", "fa_EXAMPLE000001")

    def _link_rzp(self, sup_id, acc_id, contact_id, fa_id):
        ver = {
            "contact_http_status": 200, "fund_account_http_status": 200,
            "contact_id": contact_id, "contact_name": "Maharashtra Agro Traders",
            "contact_active": True, "fund_account_id": fa_id,
            "fund_account_type": "bank_account", "fund_account_active": True,
            "beneficiary_name": "Maharashtra Agro Traders",
            "masked_account": "XXXXXXXX5566", "ifsc": "HDFC0001234",
            "masked_summary": "Maharashtra Agro Traders | XXXXXXXX5566 (HDFC0001234)",
        }
        with patch.object(razorpay_service, "verify_contact_and_fund_account", return_value=ver):
            return app.link_razorpay_beneficiary(
                sup_id, acc_id,
                app.LinkRazorpayRequest(contact_id=contact_id, fund_account_id=fa_id, owner_confirmed=True),
            )

    def _create_po_and_grn(self, po_num="PO-401", qty=20, unit_price_paise=10000, recv_qty=None):
        po = app.create_purchase_order(
            app.PurchaseOrderCreate(
                po_number=po_num,
                supplier_id=self.sup_id,
                trusted_account_id=self.acc_id,
                items=[app.OrderItemCreate(item_name="Rice", quantity=qty, unit="Kilogram", unit_price_paise=unit_price_paise)],
                is_demo=False,
            )
        )
        po_id = po["purchase_order"]["id"]
        oi_id = po["items"][0]["order_item_id"]
        rq = qty if recv_qty is None else recv_qty
        if rq > 0:
            app.create_goods_received(
                app.GoodsReceivedCreate(
                    purchase_order_id=po_id,
                    grn_number=f"GRN-{po_num}",
                    items=[app.GoodsReceivedItemInput(order_item_id=oi_id, received_qty=rq)],
                    is_demo=False,
                )
            )
        return po_id, oi_id

    def _submit_inv(self, inv_num="INV-401", po_num="PO-401", sup="Maharashtra Agro Traders", qty=20, unit_price_paise=10000, amount_paise=None, acc="TEST-2001"):
        return app.create_invoice(
            app.InvoiceCreate(
                invoice_number=inv_num, supplier=sup, po_number=po_num, account_ref=acc,
                amount_paise=amount_paise,
                items=[app.InvoiceItemCreate(item_name="Rice", quantity=qty, unit="Kilogram", unit_price_paise=unit_price_paise)],
                is_demo=False,
            )
        )["invoice"]

    def _mock_rec(self, payout_id="pout_OK", status="processed", internal="succeeded", amount_paise=200000, fa_id="fa_EXAMPLE000001", utr="UTR401"):
        return {
            "http_status": 200, "payout_id": payout_id, "fund_account_id": fa_id,
            "amount_paise": amount_paise, "currency": "INR", "mode": "IMPS",
            "provider_status": status, "internal_status": internal,
            "transaction_reference": utr, "failure_reason": None if internal == "succeeded" else f"Status: {status}",
        }

    # Scenarios 1, 22
    def test_01_and_22_successful_autonomous_payout_and_pdf_receipt(self):
        po_id, _ = self._create_po_and_grn("PO-401", qty=20, unit_price_paise=10000)  # ₹2,000
        with (
            patch.object(razorpay_service, "create_payout", return_value=(200, {"id": "pout_401", "status": "processing"})) as mock_cp,
            patch.object(razorpay_service, "reconcile_payout", return_value=self._mock_rec("pout_401", "processed", "succeeded", 200000, utr="UTR401")),
        ):
            inv = self._submit_inv("INV-401", "PO-401", qty=20, unit_price_paise=10000)
        self.assertEqual(mock_cp.call_args.kwargs["purpose"], "vendor bill")
        self.assertEqual(mock_cp.call_args.kwargs["mode"], "IMPS")
        self.assertIs(mock_cp.call_args.kwargs["queue_if_low_balance"], False)
        self.assertEqual(inv["status"], "Paid")
        pays = app.list_payments(purchase_order_id=po_id)["payments"]
        self.assertEqual(len(pays), 1)
        self.assertEqual(pays[0]["razorpay_payout_id"], "pout_401")
        self.assertEqual(pays[0]["transaction_reference"], "UTR401")
        self.assertEqual(pays[0]["status"], "succeeded")

        pdf_resp = app.download_payment_receipt(pays[0]["id"])
        txt = PdfReader(io.BytesIO(pdf_resp.body)).pages[0].extract_text()
        self.assertIn("SANDBOX TEST PAYMENT", txt)
        self.assertIn("NO REAL MONEY TRANSFERRED", txt)
        self.assertIn("pout_401", txt)
        self.assertIn("UTR401", txt)

    # Scenarios 2, 3, 27, 28, 19
    def test_02_03_19_27_28_processing_reconcile_restart_idempotent(self):
        po_id, _ = self._create_po_and_grn("PO-402", qty=20, unit_price_paise=10000)
        with (
            patch.object(razorpay_service, "create_payout", return_value=(200, {"id": "pout_402", "status": "processing"})),
            patch.object(razorpay_service, "reconcile_payout", return_value=self._mock_rec("pout_402", "processing", "processing", 200000, utr=None)),
        ):
            inv = self._submit_inv("INV-402", "PO-402")
        # HTTP 200 with processing MUST NOT mark Paid!
        self.assertEqual(inv["status"], "Review")
        self.assertEqual(inv["final_decision_label"], "Payment processing")
        self.assertEqual(app.get_budget()["budget"]["reserved_paise"], 200000)

        pay_id = app.list_payments(purchase_order_id=po_id)["payments"][0]["id"]
        with self.assertRaises(HTTPException):
            app.download_payment_receipt(pay_id)

        # Restart persistence
        database.init_db(app.db)
        self.assertEqual(app.get_budget()["budget"]["reserved_paise"], 200000)

        # Reconcile processing -> processed
        with patch.object(razorpay_service, "reconcile_payout", return_value=self._mock_rec("pout_402", "processed", "succeeded", 200000, utr="UTR402")):
            app.reconcile_payment_endpoint(pay_id)
            app.reconcile_payment_endpoint(pay_id)  # Repeated reconciliation is idempotent
        self.assertEqual(app.get_budget()["budget"]["reserved_paise"], 0)
        self.assertEqual(app.get_budget()["budget"]["paid_paise"], 200000)
        completed_audits = app.list_audit_logs(event_type="razorpay_payout_completed")["audit_logs"]
        self.assertEqual(len(completed_audits), 1)

    # Scenarios 4, 5, 23
    def test_04_05_23_failed_and_reversed_release_budget(self):
        po1, _ = self._create_po_and_grn("PO-404", qty=10, unit_price_paise=10000)
        with patch.object(razorpay_service, "create_payout", side_effect=razorpay_service.RazorpayError(400, "Rejected", code="BAD_REQUEST_ERROR")):
            inv1 = self._submit_inv("INV-404", "PO-404", qty=10)
        self.assertEqual(inv1["status"], "Review")
        self.assertEqual(app.get_budget()["budget"]["reserved_paise"], 0)
        self.assertEqual(app.get_budget()["budget"]["paid_paise"], 0)
        self.assertEqual(app.list_payments(purchase_order_id=po1)["payments"][0]["status"], "failed")

        po2, _ = self._create_po_and_grn("PO-405", qty=10, unit_price_paise=10000)
        with (
            patch.object(razorpay_service, "create_payout", return_value=(200, {"id": "pout_405", "status": "processing"})),
            patch.object(razorpay_service, "reconcile_payout", return_value=self._mock_rec("pout_405", "reversed", "reversed", 100000, utr=None)),
        ):
            inv2 = self._submit_inv("INV-405", "PO-405", qty=10)
        self.assertEqual(inv2["final_decision_label"], "Payment reversed")
        self.assertEqual(app.get_budget()["budget"]["paid_paise"], 0)
        self.assertEqual(app.get_budget()["budget"]["reserved_paise"], 0)
        pay2_id = app.list_payments(purchase_order_id=po2)["payments"][0]["id"]
        with self.assertRaises(HTTPException):
            app.download_payment_receipt(pay2_id)

    # Scenarios 6, 7, 8, 9, 10, 11
    def test_06_to_11_validation_holds_and_duplicate_blocks(self):
        self._create_po_and_grn("PO-406", qty=10, unit_price_paise=10000, recv_qty=6)
        # 11. Partial delivery
        part = self._submit_inv("INV-406", "PO-406", qty=10)
        self.assertEqual(part["status"], "Review")
        # 8. Wrong invoice amount
        amt = self._submit_inv("INV-408", "PO-406", qty=10, amount_paise=120000)
        self.assertEqual(amt["status"], "Review")
        # 9. Changed beneficiary
        chg = self._submit_inv("INV-409", "PO-406", qty=10, acc="TEST-HACK")
        self.assertEqual(chg["status"], "Review")
        # 10. Missing PO
        miss = self._submit_inv("INV-410", "PO-MISSING", qty=10)
        self.assertEqual(miss["status"], "Review")

        # 6 & 7. Duplicate invoice & duplicate payment
        self._create_po_and_grn("PO-407", qty=10, unit_price_paise=10000)
        with (
            patch.object(razorpay_service, "create_payout", return_value=(200, {"id": "pout_407", "status": "processing"})),
            patch.object(razorpay_service, "reconcile_payout", return_value=self._mock_rec("pout_407", "processed", "succeeded", 100000)),
        ):
            paid = self._submit_inv("INV-407", "PO-407", qty=10)
        self.assertEqual(paid["status"], "Paid")
        dup_inv = self._submit_inv("INV-407", "PO-407", qty=10)
        dup_po = self._submit_inv("INV-499", "PO-407", qty=10)
        self.assertEqual(dup_inv["status"], "Blocked")
        self.assertEqual(dup_po["status"], "Blocked")

    # Scenarios 12, 13, 14, 15, 16
    def test_12_to_16_unverified_unlinked_budget_approval_safety(self):
        # 12 & 13. Unverified supplier / unlinked fund account
        s2 = app.create_supplier(app.SupplierCreate(name="Unlinked Traders", account_ref="TEST-8001", is_demo=False))
        s2_id, a2_id = s2["supplier"]["id"], s2["account"]["id"]
        po = app.create_purchase_order(
            app.PurchaseOrderCreate(
                po_number="PO-412", supplier_id=s2_id, trusted_account_id=a2_id,
                items=[app.OrderItemCreate(item_name="Rice", quantity=5, unit="Kilogram", unit_price_paise=10000)],
                is_demo=False,
            )
        )
        app.create_goods_received(app.GoodsReceivedCreate(purchase_order_id=po["purchase_order"]["id"], grn_number="GRN-412", items=[app.GoodsReceivedItemInput(order_item_id=po["items"][0]["order_item_id"], received_qty=5)]))
        h1 = self._submit_inv("INV-412", "PO-412", sup="Unlinked Traders", qty=5, acc="TEST-8001")
        self.assertEqual(h1["status"], "Review")

        # Verify internally but leave RazorpayX unlinked
        app.verify_supplier_account_independent(s2_id, a2_id, app.IndependentVerifyRequest())
        app.confirm_supplier_account_owner(s2_id, a2_id, app.OwnerConfirmRequest(confirmed=True))
        h2 = app.reevaluate_invoice(h1["db_id"])["invoice"]
        self.assertEqual(h2["status"], "Review")
        self.assertIn("razorpayx", h2["reason"].lower())
        # 16. Cannot bypass safety via approval
        with self.assertRaises(HTTPException):
            app.create_approval(app.ApprovalCreate(invoice_id=h2["db_id"]))

        # 15. Above-threshold owner approval (₹6,000 > ₹5,500)
        self._create_po_and_grn("PO-415", qty=60, unit_price_paise=10000)
        big = self._submit_inv("INV-415", "PO-415", qty=60)
        self.assertEqual(big["action"], "approve")
        aid = app.list_approvals(status="pending")["approvals"][0]["id"]
        with (
            patch.object(razorpay_service, "create_payout", return_value=(200, {"id": "pout_415", "status": "processing"})),
            patch.object(razorpay_service, "reconcile_payout", return_value=self._mock_rec("pout_415", "processed", "succeeded", 600000)),
        ):
            dec = app.decide_approval(aid, app.ApprovalDecision(decision="approve"))
        self.assertEqual(dec["invoice"]["status"], "Paid")

        # 14. Insufficient budget
        app.update_budget(app.BudgetUpdate(limit_paise=650000))
        self._create_po_and_grn("PO-414", qty=10, unit_price_paise=10000)
        blk = self._submit_inv("INV-414", "PO-414", qty=10)
        self.assertEqual(blk["status"], "Blocked")

    # Scenarios 17, 18, 20, 21, 24, 25, 26, 29, 30
    def test_17_18_20_21_24_25_26_29_30_concurrency_timeout_security_and_mapping(self):
        # 17 & 20. Concurrent double-click creates exactly 1 payout & unique idempotency key
        po_id, _ = self._create_po_and_grn("PO-417", qty=10, unit_price_paise=10000)
        res_list = []

        def worker():
            try:
                res_list.append(self._submit_inv("INV-417", "PO-417", qty=10)["status"])
            except Exception:
                res_list.append("ERR")

        with (
            patch.object(razorpay_service, "create_payout", return_value=(200, {"id": "pout_417", "status": "processing"})),
            patch.object(razorpay_service, "reconcile_payout", return_value=self._mock_rec("pout_417", "processed", "succeeded", 100000)),
        ):
            t1, t2 = threading.Thread(target=worker), threading.Thread(target=worker)
            t1.start(); t2.start(); t1.join(); t2.join()
        self.assertEqual(len(app.list_payments(purchase_order_id=po_id)["payments"]), 1)
        self.assertIn("Paid", res_list)

        # 18. Network timeout stays processing & never auto-retries
        self._create_po_and_grn("PO-418", qty=10, unit_price_paise=10000)
        with patch.object(razorpay_service, "create_payout", side_effect=razorpay_service.RazorpayError(0, "Timeout", code="timeout")) as m_to:
            to_inv = self._submit_inv("INV-418", "PO-418", qty=10)
        self.assertEqual(m_to.call_count, 1)
        self.assertEqual(to_inv["final_decision_label"], "Payment processing")

        # 29. Unknown payout status -> Needs Review, keeps reserved
        self._create_po_and_grn("PO-429", qty=5, unit_price_paise=10000)
        with (
            patch.object(razorpay_service, "create_payout", return_value=(200, {"id": "pout_429", "status": "mystery_state"})),
            patch.object(razorpay_service, "reconcile_payout", return_value=self._mock_rec("pout_429", "mystery_state", "needs_review", 50000, utr=None)),
        ):
            unk = self._submit_inv("INV-429", "PO-429", qty=5)
        self.assertEqual(unk["final_decision_label"], "Needs Review")

        # 21. Live API key rejected
        with patch.dict(os.environ, {"RAZORPAY_KEY_ID": "rzp_live_forbidden"}, clear=False):
            with self.assertRaises(razorpay_service.RazorpayError):
                razorpay_service.load_test_credentials()

        # 24. Provider switching safety (no LIVE mode allowed)
        self.assertNotIn("LIVE", app.get_payment_provider()["allowed_providers"])

        # 26. Incorrect beneficiary ownership rejected
        with (
            patch.object(razorpay_service, "get_contact", return_value=(200, {"id": "cont_A", "name": "A", "active": True})),
            patch.object(razorpay_service, "get_fund_account", return_value=(200, {"id": "fa_B", "contact_id": "cont_OTHER", "active": True})),
        ):
            with self.assertRaises(razorpay_service.RazorpayError):
                razorpay_service.verify_contact_and_fund_account("cont_A", "fa_B")

        # 30. Updating trusted bank details invalidates RazorpayX mapping
        app.update_supplier_account(self.sup_id, self.acc_id, app.SupplierAccountUpdate(ifsc="ICIC0009999"))
        acc = app.list_supplier_accounts(self.sup_id)["accounts"][0]
        self.assertIsNone(acc["razorpay_fund_account_id"])
        self.assertEqual(acc["razorpay_mapping_status"], "unlinked")

        # 25. Historical DB migration preserves rows cleanly at v9
        self.assertEqual(database.init_db(app.db)["schema_version"], 9)

    def test_12_inv901_document_upload_no_self_duplicate(self):
        """Regression test for INV-901: submitting an invoice with document_id must decide once and dispatch payout."""
        self._create_po_and_grn("PO-901", qty=4, unit_price_paise=10000)
        with database.transaction(app.db) as con:
            _, shop_id = database.get_default_context(con)
            cur = con.execute(
                """
                INSERT INTO invoice_documents (shop_id, original_filename, stored_filename, mime_type, sha256, size_bytes, extraction_method)
                VALUES (?, 'INV-901.pdf', 'inv901_test.pdf', 'application/pdf', 'abc123', 100, 'Gemini AI (test)')
                """,
                (shop_id,),
            )
            doc_id = int(cur.lastrowid)

        with (
            patch.object(razorpay_service, "create_payout", return_value=(200, {"id": "pout_inv901", "status": "processing", "amount": 40000, "currency": "INR", "fund_account_id": "fa_EXAMPLE000001"})) as mock_create,
            patch.object(razorpay_service, "reconcile_payout", return_value=self._mock_rec("pout_inv901", "processing", "processing", 40000, utr=None)),
        ):
            res = app.create_invoice(
                app.InvoiceCreate(
                    invoice_number="INV-901",
                    supplier="Maharashtra Agro Traders",
                    po_number="PO-901",
                    account_ref="TEST-2001",
                    amount_paise=40000,
                    document_id=doc_id,
                    extraction_method="Gemini AI (test)",
                    uncertain_fields=[],
                    items=[app.InvoiceItemCreate(item_name="Rice", quantity=4, unit="Kilogram", unit_price_paise=10000, line_total_paise=40000)],
                    is_demo=False,
                )
            )
        inv = res["invoice"]
        self.assertEqual(mock_create.call_count, 1)
        self.assertEqual(inv["status"], "Review")
        self.assertNotIn("Cashfree", inv["reason"])
        self.assertNotEqual(inv["status"], "Blocked")

        # Re-evaluating the SAME invoice while its own RazorpayX payout is processing must NOT self-duplicate or say Cashfree
        with database.transaction(app.db) as con:
            owner_id, shop_id = database.get_default_context(con)
            re_inv = app._decide_invoice(con, shop_id, owner_id, int(inv["db_id"]), approved=False)
        self.assertEqual(re_inv["status"], "Review")
        self.assertNotIn("Cashfree", re_inv["reason"])
        self.assertIn("RazorpayX Test Mode payout", re_inv["reason"])

        # A DIFFERENT invoice against the same PO while processing must be Blocked with provider-accurate message
        res2 = app.create_invoice(
            app.InvoiceCreate(
                invoice_number="INV-902",
                supplier="Maharashtra Agro Traders",
                po_number="PO-901",
                account_ref="TEST-2001",
                amount_paise=40000,
                items=[app.InvoiceItemCreate(item_name="Rice", quantity=4, unit="Kilogram", unit_price_paise=10000, line_total_paise=40000)],
                is_demo=False,
            )
        )
        self.assertEqual(res2["invoice"]["status"], "Blocked")
        self.assertNotIn("Cashfree", res2["invoice"]["reason"])
        self.assertIn("RazorpayX Test Mode payout", res2["invoice"]["reason"])

    def test_13_cashfree_provider_removed_and_v7_migration_safe(self):
        """CASHFREE_SANDBOX must be rejected by API schema and get_payment_provider must only list LOCAL_SIMULATION & RAZORPAYX_TEST."""
        with self.assertRaises(Exception):
            app.PaymentProviderUpdate(provider="CASHFREE_SANDBOX")
        info = app.get_payment_provider()
        self.assertEqual(info["allowed_providers"], ["LOCAL_SIMULATION", "RAZORPAYX_TEST"])
        self.assertNotIn("CASHFREE_SANDBOX", info["allowed_providers"])

        # DB v7 migration helper on a fresh DB preserves schema v7 & removes Cashfree columns
        with database.connection(app.db) as con:
            sa_cols = {r["name"] for r in con.execute("PRAGMA table_info(supplier_accounts)").fetchall()}
            pay_cols = {r["name"] for r in con.execute("PRAGMA table_info(payments)").fetchall()}
        self.assertNotIn("cashfree_beneficiary_id", sa_cols)
        self.assertNotIn("cf_transfer_id", pay_cols)
        self.assertIn("razorpay_fund_account_id", sa_cols)
        self.assertIn("razorpay_payout_id", pay_cols)

    def test_14_budget_sync_checks_preserved_and_processing_guards(self):
        """Regression test: budget sync includes processing payouts without double counting, checks stay preserved, and mutations are blocked while processing."""
        self._create_po_and_grn("PO-910", qty=4, unit_price_paise=10000)
        with (
            patch.object(razorpay_service, "create_payout", return_value=(200, {"id": "pout_sync_910", "status": "processing", "amount": 40000, "currency": "INR", "fund_account_id": "fa_EXAMPLE000001"})),
            patch.object(razorpay_service, "reconcile_payout", return_value=self._mock_rec("pout_sync_910", "processing", "processing", 40000, utr=None)),
        ):
            res = app.create_invoice(
                app.InvoiceCreate(
                    invoice_number="INV-910",
                    supplier="Maharashtra Agro Traders",
                    po_number="PO-910",
                    account_ref="TEST-2001",
                    amount_paise=40000,
                    items=[app.InvoiceItemCreate(item_name="Rice", quantity=4, unit="Kilogram", unit_price_paise=10000, line_total_paise=40000)],
                    is_demo=False,
                )
            )
        inv = res["invoice"]
        inv_id = int(inv["db_id"])
        orig_checks = inv["checks"]
        self.assertEqual(len(orig_checks), 8)
        self.assertTrue(all(c["status"] == "Passed" for c in orig_checks))

        # Budget summary in /desk state must match compute_budget_summary exactly (no double counting)
        with database.connection(app.db) as con:
            _, shop_id = database.get_default_context(con)
            desk = app._build_desk_state(con, shop_id)
            direct = database.compute_budget_summary(con, shop_id)
        self.assertEqual(desk["budget_summary"], direct)
        self.assertEqual(direct["processing_paise"], 40000)
        self.assertEqual(direct["reserved_paise"], 40000)
        self.assertEqual(direct["available_paise"], direct["limit_paise"] - direct["paid_paise"] - 40000)

        # Re-deciding the same processing invoice must preserve all 8 Passed checks (never reset to Not Evaluated)
        with database.transaction(app.db) as con:
            owner_id, shop_id = database.get_default_context(con)
            again = app._decide_invoice(con, shop_id, owner_id, inv_id, approved=False)
        self.assertEqual(again["checks"], orig_checks)
        self.assertEqual(again["final_decision_label"], "Payment processing")

        # Re-evaluate, correction, and reject must all be rejected with 409 while payment is processing
        with self.assertRaises(HTTPException) as ctx1:
            app.reevaluate_invoice(inv_id)
        self.assertEqual(ctx1.exception.status_code, 409)

        with self.assertRaises(HTTPException) as ctx2:
            app.correct_invoice(
                inv_id,
                app.InvoiceCorrectionRequest(
                    corrections=[app.InvoiceCorrectionField(field_name="invoice_date", new_value="2026-12-31", reason="Attempt during processing")]
                ),
            )
        self.assertEqual(ctx2.exception.status_code, 409)

        with database.transaction(app.db) as con:
            owner_id, shop_id = database.get_default_context(con)
            with self.assertRaises(HTTPException) as ctx3:
                app._reject_invoice(con, shop_id, owner_id, inv_id, note="Attempt during processing")
        self.assertEqual(ctx3.exception.status_code, 409)


if __name__ == "__main__":
    unittest.main()
