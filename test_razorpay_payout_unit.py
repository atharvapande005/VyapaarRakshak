"""Mocked automated tests for razorpay_service.py and test_razorpay_payout.py.

Never makes external network calls and never initiates any real/sandbox payout.
"""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import razorpay_service
import test_razorpay_payout


class RazorpayPayoutDiagnosticTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state_path = Path(self.tmp.name) / "diag_state.json"
        self.env = patch.dict(
            os.environ,
            {
                "RAZORPAY_KEY_ID": "rzp_test_mock_1234",
                "RAZORPAY_KEY_SECRET": "mock_secret_5678",
                "RAZORPAYX_ACCOUNT_NUMBER": "2323230000112233",
            },
            clear=False,
        )
        self.env.start()
        self.addCleanup(self.env.stop)

    def test_01_live_key_rejected(self):
        with patch.dict(os.environ, {"RAZORPAY_KEY_ID": "rzp_live_forbidden"}, clear=False):
            with self.assertRaises(razorpay_service.RazorpayError) as ctx:
                razorpay_service.create_payout(
                    fund_account_id="fa_EXAMPLE000001",
                    amount_paise=1000,
                    idempotency_key="11111111-1111-1111-1111-111111111111",
                )
            self.assertEqual(ctx.exception.code, "live_key_rejected")

    def test_02_status_classification_only_processed_succeeds(self):
        self.assertEqual(razorpay_service.classify_payout_status("processed"), "succeeded")
        self.assertEqual(razorpay_service.classify_payout_status("processing"), "processing")
        self.assertEqual(razorpay_service.classify_payout_status("queued"), "processing")
        self.assertEqual(razorpay_service.classify_payout_status("pending"), "processing")
        self.assertEqual(razorpay_service.classify_payout_status("failed"), "failed")
        self.assertEqual(razorpay_service.classify_payout_status("rejected"), "failed")
        self.assertEqual(razorpay_service.classify_payout_status("cancelled"), "failed")
        self.assertEqual(razorpay_service.classify_payout_status("reversed"), "reversed")

    def test_03_verify_contact_and_fund_account_checks(self):
        with (
            patch.object(razorpay_service, "get_contact", return_value=(200, {"id": "cont_EXAMPLE000001", "name": "Maharashtra Agro Traders", "active": True})),
            patch.object(razorpay_service, "get_fund_account", return_value=(200, {"id": "fa_EXAMPLE000001", "contact_id": "cont_OTHER", "active": True})),
        ):
            with self.assertRaises(razorpay_service.RazorpayError) as ctx:
                razorpay_service.verify_contact_and_fund_account("cont_EXAMPLE000001", "fa_EXAMPLE000001")
            self.assertEqual(ctx.exception.code, "contact_fund_account_mismatch")

    def test_04_create_payout_payload_and_idempotency_header(self):
        captured = {}

        class _FakeResp:
            status = 200
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def read(self):
                return json.dumps({"id": "pout_MOCK001", "amount": 1000, "status": "processing"}).encode("utf-8")

        def fake_open(req, timeout=20):
            captured["url"] = req.full_url
            captured["idem"] = req.get_header("X-payout-idempotency")
            captured["payload"] = json.loads(req.data.decode("utf-8"))
            return _FakeResp()

        with patch.object(razorpay_service._OPENER, "open", side_effect=fake_open):
            st, data = razorpay_service.create_payout(
                fund_account_id="fa_EXAMPLE000001",
                amount_paise=1000,
                idempotency_key="11111111-2222-3333-4444-555555555555",
            )
        self.assertEqual(st, 200)
        self.assertEqual(data["id"], "pout_MOCK001")
        self.assertEqual(captured["url"], "https://api.razorpay.com/v1/payouts")
        self.assertEqual(captured["idem"], "11111111-2222-3333-4444-555555555555")
        self.assertEqual(captured["payload"]["amount"], 1000)
        self.assertEqual(captured["payload"]["currency"], "INR")
        self.assertEqual(captured["payload"]["mode"], "IMPS")
        self.assertEqual(captured["payload"]["purpose"], "vendor bill")
        self.assertIs(captured["payload"]["queue_if_low_balance"], False)

        # Redaction check: account number must never appear in sanitized text
        sanitized = razorpay_service._sanitize_text("Error on account 2323230000112233 key rzp_test_mock_1234", "rzp_test_mock_1234", "mock_secret_5678")
        self.assertNotIn("2323230000112233", sanitized)
        self.assertNotIn("rzp_test_mock_1234", sanitized)

    def test_05_diagnostic_default_is_readonly_and_execute_prevents_duplicates(self):
        fake_ver = {
            "contact_http_status": 200, "fund_account_http_status": 200,
            "contact_id": "cont_EXAMPLE000001", "contact_name": "Maharashtra Agro Traders",
            "contact_active": True, "fund_account_id": "fa_EXAMPLE000001",
            "fund_account_type": "bank_account", "fund_account_active": True,
        }
        with (
            patch.object(razorpay_service, "verify_contact_and_fund_account", return_value=fake_ver),
            patch.object(razorpay_service, "create_payout") as mock_create,
        ):
            rc = test_razorpay_payout.run_diagnostic(execute_test=False, state_path=self.state_path)
            self.assertEqual(rc, 0)
            self.assertEqual(mock_create.call_count, 0)

        with (
            patch.object(razorpay_service, "verify_contact_and_fund_account", return_value=fake_ver),
            patch.object(razorpay_service, "create_payout", return_value=(200, {"id": "pout_MOCK999", "amount": 1000, "status": "processing"})) as mock_create,
            patch.object(razorpay_service, "get_payout_status", return_value=(200, {"id": "pout_MOCK999", "amount": 1000, "status": "processed", "utr": "UTR999"})) as mock_get,
        ):
            rc1 = test_razorpay_payout.run_diagnostic(execute_test=True, state_path=self.state_path)
            rc2 = test_razorpay_payout.run_diagnostic(execute_test=True, state_path=self.state_path)
            self.assertEqual(rc1, 0)
            self.assertEqual(rc2, 0)
            self.assertEqual(mock_create.call_count, 1)  # Duplicate prevented on second run!
            self.assertEqual(mock_get.call_count, 2)

    def test_06_timeout_marks_ambiguous_and_blocks_retry(self):
        fake_ver = {
            "contact_http_status": 200, "fund_account_http_status": 200,
            "contact_id": "cont_EXAMPLE000001", "contact_name": "Maharashtra Agro Traders",
            "contact_active": True, "fund_account_id": "fa_EXAMPLE000001",
            "fund_account_type": "bank_account", "fund_account_active": True,
        }
        with (
            patch.object(razorpay_service, "verify_contact_and_fund_account", return_value=fake_ver),
            patch.object(razorpay_service, "create_payout", side_effect=razorpay_service.RazorpayError(0, "Timeout", code="timeout")) as mock_create,
        ):
            rc1 = test_razorpay_payout.run_diagnostic(execute_test=True, state_path=self.state_path)
            rc2 = test_razorpay_payout.run_diagnostic(execute_test=True, state_path=self.state_path)
            self.assertEqual(rc1, 1)
            self.assertEqual(rc2, 1)
            self.assertEqual(mock_create.call_count, 1)  # No blind retry with new UUID!
            saved = json.loads(self.state_path.read_text(encoding="utf-8"))
            self.assertEqual(saved["state"], "ambiguous")

    def test_07_failed_validation_archived_before_new_uuid(self):
        fake_ver = {
            "contact_http_status": 200, "fund_account_http_status": 200,
            "contact_id": "cont_EXAMPLE000001", "contact_name": "Maharashtra Agro Traders",
            "contact_active": True, "fund_account_id": "fa_EXAMPLE000001",
            "fund_account_type": "bank_account", "fund_account_active": True,
        }
        prior = {
            "idempotency_key": "old-uuid-400",
            "purpose": "vendor",
            "state": "failed",
            "payout_id": None,
            "error_code": "BAD_REQUEST_ERROR",
            "error_message": "Invalid purpose: vendor",
        }
        self.state_path.write_text(json.dumps(prior), encoding="utf-8")
        with (
            patch.object(razorpay_service, "verify_contact_and_fund_account", return_value=fake_ver),
            patch.object(razorpay_service, "create_payout", return_value=(200, {"id": "pout_NEW", "amount": 1000, "status": "processing"})) as mock_create,
            patch.object(razorpay_service, "get_payout_status", return_value=(200, {"id": "pout_NEW", "amount": 1000, "status": "processed"})),
        ):
            rc = test_razorpay_payout.run_diagnostic(execute_test=True, state_path=self.state_path)
        self.assertEqual(rc, 0)
        self.assertEqual(mock_create.call_count, 1)
        self.assertEqual(mock_create.call_args.kwargs["purpose"], "vendor bill")
        saved = json.loads(self.state_path.read_text(encoding="utf-8"))
        self.assertNotEqual(saved["idempotency_key"], "old-uuid-400")
        self.assertEqual(len(saved["history"]), 1)
        self.assertEqual(saved["history"][0]["idempotency_key"], "old-uuid-400")


if __name__ == "__main__":
    unittest.main()
