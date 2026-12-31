"""Automated tests for the isolated RP-1 Evaluation Dashboard & Engine."""
from __future__ import annotations

import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from pypdf import PdfReader

import app
import database
import evaluation_engine
import razorpay_service


class EvaluationEngineTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.old_db = app.db
        self.addCleanup(setattr, app, "db", self.old_db)
        app.db = Path(self.tmp.name) / "eval_test.sqlite3"
        database.init_db(app.db, backup_dir=Path(self.tmp.name) / "backups")

    def test_zero_denominators_return_na(self):
        m = evaluation_engine.compute_metrics([])
        self.assertEqual(m["total_evaluated"], 0)
        self.assertEqual(m["matching_accuracy"]["display"], "N/A")
        self.assertEqual(m["first_decision_accuracy"]["display"], "N/A")
        self.assertEqual(m["approval_compliance"]["display"], "N/A")
        self.assertEqual(m["duplicate_detection"]["display"], "N/A")
        self.assertEqual(m["changed_payee_detection"]["display"], "N/A")
        self.assertEqual(m["false_positive_rate"]["display"], "N/A")
        self.assertEqual(m["unsafe_prevented"]["display"], "N/A")
        self.assertEqual(m["prevented_amount_paise"], 0)

    def test_false_positives_and_missed_risks(self):
        rows = [
            {"expected_decision": "Pay", "actual_decision": "Hold", "risk_category": "genuine_match", "is_unsafe_if_paid": False, "risk_amount_paise": 0, "expected_po_match": True, "actual_po_match": True},
            {"expected_decision": "Block", "actual_decision": "Pay", "risk_category": "duplicate_invoice", "is_unsafe_if_paid": True, "risk_amount_paise": 500000, "expected_po_match": True, "actual_po_match": True},
            {"expected_decision": "Hold", "actual_decision": "Hold", "risk_category": "changed_payee", "is_unsafe_if_paid": True, "risk_amount_paise": 200000, "expected_po_match": True, "actual_po_match": True},
        ]
        m = evaluation_engine.compute_metrics(rows)
        self.assertEqual(m["false_positives"], 1)
        self.assertEqual(m["false_positive_rate"]["display"], "100.0% (1/1)")
        self.assertEqual(m["missed_risks"], 1)
        self.assertEqual(m["duplicate_detection"]["display"], "0.0% (0/1)")
        self.assertEqual(m["changed_payee_detection"]["display"], "100.0% (1/1)")
        self.assertEqual(m["unsafe_prevented"]["display"], "50.0% (1/2)")
        self.assertEqual(m["prevented_amount_paise"], 200000)

    def test_blind_manual_pack_hides_answers_and_scores(self):
        pack = evaluation_engine.get_blind_manual_pack("rp1_extended")
        self.assertEqual(len(pack["cases"]), 16)
        self.assertEqual(pack["rules"]["weekly_budget_inr"], 20000)
        self.assertEqual(pack["rules"]["approval_threshold_inr"], 5500)
        for c in pack["cases"]:
            for forbidden in ("expected_decision", "actual_decision", "expected_note", "result", "risk_category", "is_unsafe_if_paid"):
                self.assertNotIn(forbidden, c)

    def test_isolated_run_no_razorpay_and_no_operational_mutation(self):
        with database.connection(app.db) as con:
            before_inv = con.execute("SELECT COUNT(*) FROM invoices").fetchone()[0]
            before_pay = con.execute("SELECT COUNT(*) FROM payments").fetchone()[0]
            before_bud = dict(con.execute("SELECT * FROM budgets WHERE is_active = 1").fetchone())

        with patch.object(razorpay_service, "create_payout", side_effect=AssertionError("MUST NEVER CALL RAZORPAY")):
            res = app.run_evaluation_endpoint(app.EvaluationRunRequest(dataset_id="rp1_extended"))

        run = res["run"]
        self.assertEqual(run["budget_limit_paise"], 2000000)
        self.assertEqual(run["approval_threshold_paise"], 550000)
        self.assertEqual(run["metrics"]["first_decision_accuracy"]["display"], "100.0% (16/16)")
        self.assertEqual(run["metrics"]["duplicate_detection"]["display"], "100.0% (2/2)")
        self.assertEqual(run["metrics"]["changed_payee_detection"]["display"], "100.0% (1/1)")
        self.assertEqual(run["metrics"]["false_positive_rate"]["display"], "0.0% (0/4)")

        with database.connection(app.db) as con:
            after_inv = con.execute("SELECT COUNT(*) FROM invoices").fetchone()[0]
            after_pay = con.execute("SELECT COUNT(*) FROM payments").fetchone()[0]
            after_bud = dict(con.execute("SELECT * FROM budgets WHERE is_active = 1").fetchone())
        self.assertEqual(before_inv, after_inv)
        self.assertEqual(before_pay, after_pay)
        self.assertEqual(before_bud, after_bud)

    def test_manual_session_persistence_and_reports(self):
        run = app.run_evaluation_endpoint(app.EvaluationRunRequest(dataset_id="original_week"))["run"]
        answers = {
            "EVAL-W1": "Pay", "EVAL-W2": "Pay", "EVAL-W3": "Block", "EVAL-W4": "Hold",
            "EVAL-W5": "Hold", "EVAL-W6": "Approve", "EVAL-W7": "Pay", "EVAL-W8": "Block",
        }
        sess = app.submit_manual_session(
            app.ManualSessionRequest(
                dataset_id="original_week",
                reviewer_name="Test Reviewer",
                answers=answers,
                started_at="2026-12-31T10:00:00+00:00",
                completed_at="2026-12-31T10:02:00+00:00",
                duration_seconds=120,
            )
        )["session"]
        self.assertEqual(sess["metrics"]["first_decision_accuracy"]["display"], "100.0% (8/8)")
        self.assertEqual(sess["duration_seconds"], 120)

        ov = app.evaluation_overview(dataset_id="original_week")
        self.assertIsNotNone(ov["latest_run"])
        self.assertIsNotNone(ov["latest_manual"])
        self.assertEqual(ov["latest_manual"]["reviewer_name"], "Test Reviewer")

        csv_resp = app.export_evaluation_csv(dataset_id="original_week")
        self.assertIn("EVAL-W1", csv_resp.body.decode("utf-8"))
        pdf_resp = app.export_evaluation_pdf(dataset_id="original_week")
        self.assertTrue(pdf_resp.body.startswith(b"%PDF-"))
        txt = "\n".join((p.extract_text() or "") for p in PdfReader(io.BytesIO(pdf_resp.body)).pages)
        self.assertIn("VyapaarRakshak", txt)
        self.assertIn("100.0% (8/8)", txt)
        self.assertIn("RP1-v2.0", txt)

    def test_operational_annotation_does_not_mutate_invoice_status(self):
        with database.transaction(app.db) as con:
            owner_id, shop_id = database.get_default_context(con)
            cur = con.execute(
                """
                INSERT INTO invoices (shop_id, invoice_number, canonical_invoice_number, supplier_name_raw, po_number_raw, claimed_account_ref, amount_paise, day_label, status, reason, raw_text, source, is_demo)
                VALUES (?, 'INV-901', 'INV901', 'MAHARASHTRA AGRO TRADERS', 'PO-901', 'TEST-2001', 40000, 'Upload', 'Review', 'Pending', 'raw', 'api', 0)
                """,
                (shop_id,),
            )
            inv_id = int(cur.lastrowid)

        app.save_invoice_annotation(app.InvoiceAnnotationRequest(invoice_id=inv_id, expected_decision="Pay", notes="Verified ground truth"))
        with database.connection(app.db) as con:
            inv_status = con.execute("SELECT status FROM invoices WHERE id = ?", (inv_id,)).fetchone()[0]
            ann = con.execute("SELECT expected_decision FROM invoice_annotations WHERE invoice_id = ?", (inv_id,)).fetchone()[0]
        self.assertEqual(inv_status, "Review")
        self.assertEqual(ann, "Pay")


if __name__ == "__main__":
    unittest.main()
