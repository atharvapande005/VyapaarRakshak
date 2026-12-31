"""Professional A4 PDF payment receipt generator for VyapaarRakshak using ReportLab.

Uses embedded Unicode TrueType fonts (Arial / Arial Bold on Windows, with clean
fallback) so the Indian Rupee symbol (₹) and Indian supplier names render cleanly.
Includes a subtle diagonal 'SANDBOX TEST PAYMENT' watermark behind all content
and supports multi-page layouts for invoices with many line items.

Never invents transaction references or fabricates Passed verification checks —
renders strictly the database-persisted values supplied in `receipt`.
"""
from __future__ import annotations

import io
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape as _xml_esc

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import (
    HRFlowable,
    Paragraph,
    SimpleDocTemplate,
    Spacer,
    Table,
    TableStyle,
)

# Color palette matching VyapaarRakshak fintech UI
NAVY = colors.HexColor("#0F172A")
BRAND_BLUE = colors.HexColor("#1E3A8A")
SLATE = colors.HexColor("#475569")
MUTED = colors.HexColor("#64748B")
BORDER = colors.HexColor("#CBD5E1")
BORDER_LIGHT = colors.HexColor("#E2E8F0")
BG_LIGHT = colors.HexColor("#F8FAFC")
SUCCESS_GREEN = colors.HexColor("#15803D")
SUCCESS_BG = colors.HexColor("#DCFCE7")
WARN_AMBER = colors.HexColor("#B45309")
WARN_BG = colors.HexColor("#FEF3C7")
DANGER_RED = colors.HexColor("#B91C1C")
WATERMARK_COLOR = colors.HexColor("#E2E8F0")

_FONT_REG = "Helvetica"
_FONT_BOLD = "Helvetica-Bold"
_RUPEE = "₹"
_FONTS_INITIALIZED = False

_IST = timezone(timedelta(hours=5, minutes=30))


def _ensure_fonts() -> tuple[str, str, str]:
    """Register Unicode TTF fonts supporting ₹ once per process."""
    global _FONT_REG, _FONT_BOLD, _RUPEE, _FONTS_INITIALIZED
    if _FONTS_INITIALIZED:
        return _FONT_REG, _FONT_BOLD, _RUPEE

    candidates = [
        (Path("C:/Windows/Fonts/arial.ttf"), Path("C:/Windows/Fonts/arialbd.ttf"), "VR_Arial", "VR_ArialBold"),
        (Path("C:/Windows/Fonts/segoeui.ttf"), Path("C:/Windows/Fonts/segoeuib.ttf"), "VR_Segoe", "VR_SegoeBold"),
        (Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"), Path("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"), "VR_DejaVu", "VR_DejaVuBold"),
        (Path("/usr/share/fonts/truetype/noto/NotoSans-Regular.ttf"), Path("/usr/share/fonts/truetype/noto/NotoSans-Bold.ttf"), "VR_Noto", "VR_NotoBold"),
    ]
    for reg_path, bold_path, reg_name, bold_name in candidates:
        if reg_path.exists() and bold_path.exists():
            try:
                f_reg = TTFont(reg_name, str(reg_path))
                if 0x20B9 in f_reg.face.charToGlyph:
                    pdfmetrics.registerFont(f_reg)
                    pdfmetrics.registerFont(TTFont(bold_name, str(bold_path)))
                    pdfmetrics.registerFontFamily(reg_name, normal=reg_name, bold=bold_name)
                    _FONT_REG, _FONT_BOLD, _RUPEE = reg_name, bold_name, "₹"
                    _FONTS_INITIALIZED = True
                    return _FONT_REG, _FONT_BOLD, _RUPEE
            except Exception:
                continue

    _FONT_REG, _FONT_BOLD, _RUPEE = "Helvetica", "Helvetica-Bold", "INR "
    _FONTS_INITIALIZED = True
    return _FONT_REG, _FONT_BOLD, _RUPEE


def _fmt_money_paise(paise: int, rupee_symbol: str) -> str:
    dec = (Decimal(int(paise or 0)) / Decimal("100")).quantize(Decimal("0.01"))
    return f"{rupee_symbol}{dec:,.2f}"


def _fmt_qty(val: Any) -> str:
    try:
        num = float(val)
    except (TypeError, ValueError):
        return str(val or "—")
    if num.is_integer():
        return str(int(num))
    return f"{num:.4f}".rstrip("0").rstrip(".")


def _fmt_ist_timestamp(raw_ts: str | None) -> str:
    if not raw_ts:
        return "—"
    try:
        s = str(raw_ts).strip()
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        ist_dt = dt.astimezone(_IST)
        return ist_dt.strftime("%d %b %Y, %I:%M:%S %p IST")
    except Exception:
        return str(raw_ts)


def _draw_page_chrome(canvas, doc) -> None:
    """Draw subtle diagonal watermark BEHIND content and footer on every page."""
    font_reg, font_bold, _ = _ensure_fonts()
    w, h = A4
    canvas.saveState()

    # Subtle diagonal watermark centered behind body content
    canvas.translate(w / 2.0, h / 2.0 - 20)
    canvas.rotate(38)
    canvas.setFillColor(WATERMARK_COLOR)
    canvas.setFont(font_bold, 34)
    canvas.drawCentredString(0, 14, "SANDBOX TEST PAYMENT")
    canvas.setFont(font_bold, 16)
    canvas.drawCentredString(0, -14, "NO REAL MONEY TRANSFERRED")
    canvas.restoreState()

    # Clean footer on every page
    canvas.saveState()
    canvas.setStrokeColor(BORDER_LIGHT)
    canvas.setLineWidth(0.6)
    canvas.line(18 * mm, 19 * mm, w - 18 * mm, 19 * mm)
    canvas.setFillColor(MUTED)
    canvas.setFont(font_reg, 7.5)
    canvas.drawString(18 * mm, 13.5 * mm, "Computer-generated receipt. No signature required.")
    canvas.drawRightString(w - 18 * mm, 13.5 * mm, f"Page {doc.page}")
    canvas.setFillColor(DANGER_RED)
    canvas.setFont(font_bold, 7.5)
    canvas.drawCentredString(w / 2.0, 9.0 * mm, "SANDBOX TEST PAYMENT  ·  NO REAL MONEY TRANSFERRED")
    canvas.restoreState()


def generate_payment_receipt_pdf(receipt: dict[str, Any]) -> bytes:
    """Build a professional, multi-page-capable A4 payment receipt PDF."""
    font_reg, font_bold, rupee = _ensure_fonts()
    buf = io.BytesIO()
    page_w, _ = A4
    margin_x = 18 * mm
    usable_w = page_w - 2 * margin_x

    doc = SimpleDocTemplate(
        buf,
        pagesize=A4,
        leftMargin=margin_x,
        rightMargin=margin_x,
        topMargin=11 * mm,
        bottomMargin=19 * mm,
        title=f"VyapaarRakshak Payment Receipt - {receipt.get('invoice_number') or receipt.get('payment_ref') or ''}",
        author="VyapaarRakshak",
        subject="Sandbox Test Payment Receipt",
    )

    p_brand = ParagraphStyle("brand", fontName=font_bold, fontSize=18, leading=22, textColor=colors.white)
    p_brand_sub = ParagraphStyle("brand_sub", fontName=font_reg, fontSize=9, leading=12, textColor=colors.HexColor("#DBEAFE"))
    p_hdr_right = ParagraphStyle("hdr_r", fontName=font_bold, fontSize=11, leading=15, textColor=colors.white, alignment=2)
    p_hdr_rsub = ParagraphStyle("hdr_rs", fontName=font_reg, fontSize=8.5, leading=12, textColor=colors.HexColor("#DBEAFE"), alignment=2)

    p_section = ParagraphStyle("sec", fontName=font_bold, fontSize=9.5, leading=12, textColor=BRAND_BLUE, spaceBefore=4, spaceAfter=4)
    p_label = ParagraphStyle("lbl", fontName=font_bold, fontSize=8.5, leading=11.5, textColor=SLATE)
    p_val = ParagraphStyle("val", fontName=font_reg, fontSize=8.8, leading=12, textColor=NAVY)
    p_val_bold = ParagraphStyle("valb", fontName=font_bold, fontSize=9, leading=12, textColor=NAVY)
    p_small = ParagraphStyle("sm", fontName=font_reg, fontSize=8, leading=10.5, textColor=MUTED)
    p_amt = ParagraphStyle("amt", fontName=font_bold, fontSize=22, leading=26, textColor=NAVY)
    p_amt_lbl = ParagraphStyle("amtl", fontName=font_bold, fontSize=8, leading=10, textColor=MUTED)
    p_status = ParagraphStyle("stat", fontName=font_bold, fontSize=9, leading=12, textColor=SUCCESS_GREEN, alignment=2)
    p_tbl_hdr = ParagraphStyle("th", fontName=font_bold, fontSize=8.2, leading=10.5, textColor=NAVY)
    p_tbl_hdr_r = ParagraphStyle("thr", fontName=font_bold, fontSize=8.2, leading=10.5, textColor=NAVY, alignment=2)
    p_tbl_cell = ParagraphStyle("tc", fontName=font_reg, fontSize=8.2, leading=11, textColor=NAVY)
    p_tbl_cell_r = ParagraphStyle("tcr", fontName=font_reg, fontSize=8.2, leading=11, textColor=NAVY, alignment=2)

    provider = str(receipt.get("provider") or "LOCAL_SIMULATION")
    is_rzp = provider == "RAZORPAYX_TEST"
    provider_label = "RazorpayX Test Mode" if is_rzp else "Local Simulation (Demo Ledger)"
    status_label = str(receipt.get("status_label") or ("PROCESSED (RAZORPAYX TEST)" if is_rzp else "SIMULATED PAID (LOCAL)"))
    receipt_no = str(receipt.get("payment_ref") or f"PAY-{receipt.get('payment_id') or '0'}")
    currency = str(receipt.get("currency") or "INR")
    amount_paise = int(receipt.get("amount_paise") or 0)
    ts_raw = receipt.get("reconciled_at") or receipt.get("paid_at") or receipt.get("created_at")
    ts_ist = _fmt_ist_timestamp(ts_raw)

    story: list[Any] = []

    # 1. Header Banner (navy brand bar)
    hdr_tbl = Table(
        [[
            [Paragraph("VyapaarRakshak", p_brand), Paragraph("Autonomous Supplier Payment Assistant", p_brand_sub)],
            [Paragraph("PAYMENT RECEIPT", p_hdr_right), Paragraph(f"Receipt No: {_xml_esc(receipt_no)}", p_hdr_rsub)],
        ]],
        colWidths=[usable_w * 0.60, usable_w * 0.40],
    )
    hdr_tbl.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), BRAND_BLUE),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("LEFTPADDING", (0, 0), (-1, -1), 14),
        ("RIGHTPADDING", (0, 0), (-1, -1), 14),
        ("TOPPADDING", (0, 0), (-1, -1), 12),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 12),
    ]))
    story.append(hdr_tbl)
    story.append(Spacer(1, 7))

    # 2. Prominent Payment Summary Box
    sum_tbl = Table(
        [[
            [Paragraph("AMOUNT PAID", p_amt_lbl), Paragraph(_xml_esc(_fmt_money_paise(amount_paise, rupee)), p_amt), Paragraph(f"Currency: {_xml_esc(currency)}  ·  {_xml_esc(ts_ist)}", p_small)],
            [Paragraph(_xml_esc(f"●  {status_label}"), p_status), Spacer(1, 3), Paragraph(_xml_esc(provider_label), ParagraphStyle("ps", fontName=font_reg, fontSize=8.5, leading=11, textColor=SLATE, alignment=2))],
        ]],
        colWidths=[usable_w * 0.60, usable_w * 0.40],
    )
    sum_tbl.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), BG_LIGHT),
        ("BOX", (0, 0), (-1, -1), 0.75, BORDER),
        ("LINEBEFORE", (0, 0), (0, -1), 3.5, SUCCESS_GREEN),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("LEFTPADDING", (0, 0), (-1, -1), 12),
        ("RIGHTPADDING", (0, 0), (-1, -1), 12),
        ("TOPPADDING", (0, 0), (-1, -1), 7),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 7),
    ]))
    story.append(sum_tbl)
    story.append(Spacer(1, 8))

    # 3. Payer & Beneficiary Details (two equal cards)
    shop_name = str(receipt.get("shop_name") or "Demo Kirana")
    sup_name = str(receipt.get("supplier_name") or "—")
    sup_code = str(receipt.get("supplier_code") or "—")
    bene_acc = str(receipt.get("beneficiary_display") or receipt.get("beneficiary_id") or receipt.get("account_ref_snapshot") or "—")

    party_tbl = Table(
        [[
            [
                Paragraph("PAYER DETAILS", p_section),
                Paragraph(_xml_esc(shop_name), p_val_bold),
                Paragraph("Authorized Shop Owner Account", p_small),
            ],
            "",
            [
                Paragraph("BENEFICIARY DETAILS", p_section),
                Paragraph(_xml_esc(sup_name), p_val_bold),
                Paragraph(f"Supplier ID: {_xml_esc(sup_code)}", p_small),
                Paragraph(f"Account: {_xml_esc(bene_acc)}", p_small),
            ],
        ]],
        colWidths=[usable_w * 0.48, usable_w * 0.04, usable_w * 0.48],
    )
    party_tbl.setStyle(TableStyle([
        ("BOX", (0, 0), (0, 0), 0.6, BORDER_LIGHT),
        ("BOX", (2, 0), (2, 0), 0.6, BORDER_LIGHT),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LEFTPADDING", (0, 0), (0, 0), 10),
        ("RIGHTPADDING", (0, 0), (0, 0), 10),
        ("LEFTPADDING", (2, 0), (2, 0), 10),
        ("RIGHTPADDING", (2, 0), (2, 0), 10),
        ("TOPPADDING", (0, 0), (-1, -1), 6),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
    ]))
    story.append(party_tbl)
    story.append(Spacer(1, 8))

    # 4. Transaction Details Table
    story.append(Paragraph("TRANSACTION DETAILS", p_section))
    tx_rows = [
        ("Invoice Number", str(receipt.get("invoice_number") or "—")),
        ("Purchase Order Number", str(receipt.get("po_number") or "—")),
        ("Payment Provider", provider_label),
        ("Payment Mode", str(receipt.get("payment_mode") or ("IMPS" if is_rzp else "SIMULATED"))),
        ("RazorpayX Payout ID", str(receipt.get("razorpay_payout_id") or ("Not assigned" if is_rzp else "Not applicable (Local Simulation)"))),
        ("Internal Reference ID", str(receipt.get("reference_id") or receipt.get("payment_ref") or "—")),
        ("Internal Payment ID", f"#{receipt.get('payment_id') or '—'}"),
        ("Transaction Reference / UTR", str(receipt.get("transaction_reference") or ("Not assigned" if is_rzp else "Not applicable (Local Simulation)"))),
        ("Provider Status", str(receipt.get("provider_status") or receipt.get("status") or "—").upper()),
    ]
    tx_data = [[Paragraph(_xml_esc(k), p_label), Paragraph(_xml_esc(v), p_val)] for k, v in tx_rows]
    tx_tbl = Table(tx_data, colWidths=[usable_w * 0.36, usable_w * 0.64])
    tx_tbl.setStyle(TableStyle([
        ("LINEBELOW", (0, 0), (-1, -1), 0.5, BORDER_LIGHT),
        ("LINEABOVE", (0, 0), (-1, 0), 0.75, BORDER),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LEFTPADDING", (0, 0), (-1, -1), 8),
        ("RIGHTPADDING", (0, 0), (-1, -1), 8),
        ("TOPPADDING", (0, 0), (-1, -1), 3.2),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 3.2),
    ]))
    story.append(tx_tbl)
    story.append(Spacer(1, 8))

    # 5. Invoice Line Items Table (if itemized)
    items = list(receipt.get("items") or [])
    if items:
        story.append(Paragraph("INVOICE LINE ITEMS", p_section))
        item_data: list[list[Any]] = [[
            Paragraph("Product", p_tbl_hdr),
            Paragraph("Qty", p_tbl_hdr_r),
            Paragraph("Unit", p_tbl_hdr),
            Paragraph("Unit Price", p_tbl_hdr_r),
            Paragraph("Line Total", p_tbl_hdr_r),
        ]]
        for it in items:
            item_data.append([
                Paragraph(_xml_esc(str(it.get("item_name") or it.get("product_name") or "—")), p_tbl_cell),
                Paragraph(_xml_esc(_fmt_qty(it.get("quantity"))), p_tbl_cell_r),
                Paragraph(_xml_esc(str(it.get("unit") or "—")), p_tbl_cell),
                Paragraph(_xml_esc(_fmt_money_paise(int(it.get("unit_price_paise") or 0), rupee)), p_tbl_cell_r),
                Paragraph(_xml_esc(_fmt_money_paise(int(it.get("line_total_paise") or 0), rupee)), p_tbl_cell_r),
            ])
        item_data.append([
            Paragraph("<b>Grand Total</b>", p_tbl_hdr),
            "", "", "",
            Paragraph(f"<b>{_xml_esc(_fmt_money_paise(amount_paise, rupee))}</b>", p_tbl_hdr_r),
        ])
        it_tbl = Table(
            item_data,
            colWidths=[usable_w * 0.36, usable_w * 0.12, usable_w * 0.16, usable_w * 0.18, usable_w * 0.18],
            repeatRows=1,
        )
        it_tbl.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), BG_LIGHT),
            ("BACKGROUND", (0, -1), (-1, -1), BG_LIGHT),
            ("LINEABOVE", (0, 0), (-1, 0), 0.75, BORDER),
            ("LINEBELOW", (0, 0), (-1, 0), 0.75, BORDER),
            ("LINEBELOW", (0, 1), (-1, -2), 0.4, BORDER_LIGHT),
            ("LINEABOVE", (0, -1), (-1, -1), 0.75, BORDER),
            ("LINEBELOW", (0, -1), (-1, -1), 0.75, BORDER),
            ("SPAN", (0, -1), (3, -1)),
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("LEFTPADDING", (0, 0), (-1, -1), 7),
            ("RIGHTPADDING", (0, 0), (-1, -1), 7),
            ("TOPPADDING", (0, 0), (-1, -1), 3.2),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 3.2),
        ]))
        story.append(it_tbl)
        story.append(Spacer(1, 8))

    # 6. Verification Summary (persisted values ONLY — never fabricate Passed!)
    checks = list(receipt.get("checks") or [])
    story.append(Paragraph("VERIFICATION SUMMARY (PERSISTED RECORD)", p_section))
    if checks:
        chk_data: list[list[Any]] = [[
            Paragraph("Verification Check", p_tbl_hdr),
            Paragraph("Status", p_tbl_hdr),
            Paragraph("Details", p_tbl_hdr),
        ]]
        for c in checks:
            st = str(c.get("status") or "Not Evaluated")
            st_color = SUCCESS_GREEN if st == "Passed" else (DANGER_RED if st == "Failed" else (WARN_AMBER if "Review" in st else MUTED))
            st_style = ParagraphStyle("cst", fontName=font_bold, fontSize=7.8, leading=10, textColor=st_color)
            chk_data.append([
                Paragraph(_xml_esc(str(c.get("name") or "—")), p_tbl_cell),
                Paragraph(_xml_esc(st), st_style),
                Paragraph(_xml_esc(str(c.get("detail") or "—")), p_small),
            ])
        chk_tbl = Table(
            chk_data,
            colWidths=[usable_w * 0.30, usable_w * 0.17, usable_w * 0.53],
            repeatRows=1,
        )
        chk_tbl.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), BG_LIGHT),
            ("LINEABOVE", (0, 0), (-1, 0), 0.75, BORDER),
            ("LINEBELOW", (0, 0), (-1, 0), 0.75, BORDER),
            ("LINEBELOW", (0, 1), (-1, -1), 0.4, BORDER_LIGHT),
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("LEFTPADDING", (0, 0), (-1, -1), 6),
            ("RIGHTPADDING", (0, 0), (-1, -1), 6),
            ("TOPPADDING", (0, 0), (-1, -1), 2.8),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 2.8),
        ]))
        story.append(chk_tbl)
    else:
        story.append(Paragraph("No persisted verification check breakdown is stored for this historical payment.", p_small))

    story.append(Spacer(1, 6))
    story.append(HRFlowable(width="100%", thickness=0.5, color=BORDER_LIGHT))
    story.append(Spacer(1, 4))
    story.append(Paragraph(
        "This document records a synthetic sandbox/test payout generated by VyapaarRakshak. "
        "It must not be used for real accounting, taxation, or legal proof of bank transfer.",
        p_small,
    ))

    doc.build(story, onFirstPage=_draw_page_chrome, onLaterPages=_draw_page_chrome)
    return buf.getvalue()
