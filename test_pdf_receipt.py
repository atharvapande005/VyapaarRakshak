"""Regression tests for ReportLab A4 PDF payment receipt generation."""
from __future__ import annotations

import io
import unittest

import pypdfium2
from pypdf import PdfReader

from pdf_receipt import generate_payment_receipt_pdf


def _extract_all_text(pdf_bytes: bytes) -> str:
    reader = PdfReader(io.BytesIO(pdf_bytes))
    return "\n".join((page.extract_text() or "") for page in reader.pages)


class PdfReceiptRegressionTests(unittest.TestCase):
    def test_razorpay_receipt_fields_and_rendered_non_blank(self):
        receipt = {
            "provider": "RAZORPAYX_TEST",
            "status": "succeeded",
            "status_label": "PROCESSED (RAZORPAYX TEST)",
            "payment_ref": "SIM-0008",
            "payment_id": 8,
            "shop_name": "Demo Kirana",
            "supplier_name": "Maharashtra Agro Traders",
            "supplier_code": "SUP-0005",
            "beneficiary_display": "Maharashtra Agro Traders | XXXXXXXX5566 (HDFC0001234)",
            "invoice_number": "INV-901",
            "po_number": "PO-901",
            "amount_paise": 40000,
            "currency": "INR",
            "payment_mode": "IMPS",
            "razorpay_payout_id": "pout_EXAMPLE00001",
            "reference_id": "VR-15-F8B45222E6",
            "transaction_reference": "EXAMPLE00001",
            "provider_status": "processed",
            "reconciled_at": "2026-12-31T10:44:10+00:00",
            "items": [
                {"item_name": "Rice", "quantity": 1, "unit": "Kilogram", "unit_price_paise": 5000, "line_total_paise": 5000},
                {"item_name": "Sugar", "quantity": 5, "unit": "Kilogram", "unit_price_paise": 4000, "line_total_paise": 20000},
                {"item_name": "Oil", "quantity": 1, "unit": "Litre", "unit_price_paise": 15000, "line_total_paise": 15000},
            ],
            "checks": [
                {"name": "Supplier Verification", "status": "Passed", "detail": "Matched active supplier."},
                {"name": "Goods Received Matching", "status": "Not Evaluated", "detail": "Not yet evaluated."},
            ],
        }
        pdf_bytes = generate_payment_receipt_pdf(receipt)
        self.assertTrue(pdf_bytes.startswith(b"%PDF-"))
        text = _extract_all_text(pdf_bytes)
        for token in (
            "VyapaarRakshak",
            "400.00",
            "Maharashtra Agro Traders",
            "SUP-0005",
            "INV-901",
            "PO-901",
            "SIM-0008",
            "#8",
            "pout_EXAMPLE00001",
            "EXAMPLE00001",
            "VR-15-F8B45222E6",
            "04:14:10 PM IST",
            "SANDBOX TEST PAYMENT",
            "NO REAL MONEY TRANSFERRED",
            "Not Evaluated",
        ):
            self.assertIn(token, text, f"Missing expected token in PDF text: {token}")

        # Verify rendered pixels actually contain dark readable text (not blank lines).
        doc = pypdfium2.PdfDocument(pdf_bytes)
        self.assertEqual(len(doc), 1)
        img = doc[0].render(scale=1).to_pil().convert("L")
        # Crop strictly to body text area (below blue header, above footer)
        body = img.crop((40, 260, img.width - 40, img.height - 90))
        dark_pixels = sum(1 for px in body.getdata() if px < 100)
        self.assertGreater(dark_pixels, 2000, f"Rendered receipt body appears blank ({dark_pixels} dark pixels)")

    def test_local_simulation_receipt_labels(self):
        pdf_bytes = generate_payment_receipt_pdf({
            "provider": "LOCAL_SIMULATION",
            "status": "simulated_paid",
            "status_label": "SIMULATED PAID (LOCAL)",
            "payment_ref": "SIM-0001",
            "payment_id": 1,
            "shop_name": "Demo Kirana",
            "supplier_name": "Shree Ganesh Traders",
            "supplier_code": "SUP-0001",
            "account_ref_snapshot": "TEST-1001",
            "invoice_number": "INV-001",
            "po_number": "PO-101",
            "amount_paise": 500000,
            "provider_status": "SIMULATED_PAID",
            "paid_at": "2026-12-30T13:23:47+00:00",
        })
        text = _extract_all_text(pdf_bytes)
        self.assertIn("Local Simulation", text)
        self.assertIn("Not applicable (Local Simulation)", text)
        self.assertIn("5,000.00", text)
        self.assertIn("No persisted verification check breakdown", text)

    def test_long_supplier_name_and_multipage_items(self):
        long_name = "Maharashtra Agricultural Wholesale Commodities & Logistics Private Limited India"
        items = [
            {"item_name": f"Product Item {i} Premium Quality", "quantity": i, "unit": "Kilogram", "unit_price_paise": 1000, "line_total_paise": i * 1000}
            for i in range(1, 28)
        ]
        pdf_bytes = generate_payment_receipt_pdf({
            "provider": "RAZORPAYX_TEST",
            "status": "succeeded",
            "payment_ref": "SIM-0099",
            "payment_id": 99,
            "supplier_name": long_name,
            "invoice_number": "INV-999",
            "po_number": "PO-999",
            "amount_paise": sum(x["line_total_paise"] for x in items),
            "items": items,
        })
        doc = pypdfium2.PdfDocument(pdf_bytes)
        self.assertGreaterEqual(len(doc), 2)
        text = _extract_all_text(pdf_bytes)
        self.assertIn("Maharashtra Agricultural", text)
        self.assertIn("Product Item 27", text)
        self.assertIn("Page 2", text)


if __name__ == "__main__":
    unittest.main()
