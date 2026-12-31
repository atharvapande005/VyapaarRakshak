"""Relational SQLite database management, migrations, seeding, and helpers for VyapaarRakshak.

All monetary values are stored as integer paise (1 INR = 100 paise).
Uses Python's built-in sqlite3 module with Decimal arithmetic helpers,
parameterized queries, foreign keys, transactions, and automatic pre-migration backups.
"""
from __future__ import annotations

import datetime
import json
import os
import sqlite3
import uuid
from contextlib import contextmanager
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from typing import Any, Iterator

import postgres_db
from reader import norm

DEFAULT_DB_PATH = Path(__file__).parent / "shop.sqlite3"
DEFAULT_BACKUP_DIR = Path(__file__).parent / "backups"
INTEGRITY_ERRORS = (sqlite3.IntegrityError, postgres_db.PgIntegrityError)


def get_database_url() -> str | None:
    url = os.getenv("DATABASE_URL", "").strip()
    return url or None


def _is_postgres_target(db_path: Path | str) -> bool:
    if isinstance(db_path, str) and db_path.strip().startswith(("postgresql://", "postgres://")):
        return True
    url = get_database_url()
    if not url:
        return False
    try:
        return Path(db_path).resolve() == DEFAULT_DB_PATH.resolve()
    except Exception:
        return False

SCHEMA_VERSION = 9

UNIT_OPTIONS = [
    "Kilogram",
    "Gram",
    "Litre",
    "Millilitre",
    "Piece",
    "Box",
    "Packet",
    "Dozen",
    "Other",
]

_UNIT_ALIASES = {
    "kg": "kilogram",
    "kgs": "kilogram",
    "kilogram": "kilogram",
    "kilograms": "kilogram",
    "g": "gram",
    "gm": "gram",
    "gms": "gram",
    "gram": "gram",
    "grams": "gram",
    "l": "litre",
    "ltr": "litre",
    "ltrs": "litre",
    "liter": "litre",
    "liters": "litre",
    "litre": "litre",
    "litres": "litre",
    "ml": "millilitre",
    "milliliter": "millilitre",
    "milliliters": "millilitre",
    "millilitre": "millilitre",
    "millilitres": "millilitre",
    "pc": "piece",
    "pcs": "piece",
    "piece": "piece",
    "pieces": "piece",
    "box": "box",
    "boxes": "box",
    "pkt": "packet",
    "pkts": "packet",
    "packet": "packet",
    "packets": "packet",
    "pack": "packet",
    "packs": "packet",
    "doz": "dozen",
    "dozen": "dozen",
    "dozens": "dozen",
}

# Synthetic demo seed data (kept separate from user records with is_demo=1).
DEMO_OWNER = {
    "username": "owner",
    "full_name": "Shop Owner",
    "email": "owner@demokirana.local",
    "role": "owner",
}

DEMO_SHOP = {
    "name": "Demo Kirana",
    "slug": "demo-kirana",
    "currency": "INR",
    "approval_threshold_paise": 5500 * 100,  # Rs 5,500
    "rent_reserve_paise": 3000 * 100,        # Rs 3,000
}

DEMO_BUDGET = {
    "period_type": "weekly",
    "period_start": "2026-12-28",
    "period_end": "2027-01-03",
    "limit_paise": 20000 * 100,              # Rs 20,000
    "approval_threshold_paise": 5500 * 100,
    "reserve_target_paise": 3000 * 100,
}

DEMO_SUPPLIERS = [
    {
        "name": "Shree Traders",
        "account_ref": "TEST-1001",
        "account_label": "Primary synthetic bank account",
        "bank_name": "Demo Bank",
        "contact_name": "Ramesh Gupta",
        "phone": "+91-9000000001",
        "notes": "Synthetic wholesale staples supplier.",
    },
    {
        "name": "Krishna Oil",
        "account_ref": "TEST-1002",
        "account_label": "Primary synthetic bank account",
        "bank_name": "Demo Bank",
        "contact_name": "Suresh Patel",
        "phone": "+91-9000000002",
        "notes": "Synthetic edible oil distributor.",
    },
    {
        "name": "Ganesh Foods",
        "account_ref": "TEST-1003",
        "account_label": "Primary synthetic bank account",
        "bank_name": "Demo Bank",
        "contact_name": "Mahesh Kulkarni",
        "phone": "+91-9000000003",
        "notes": "Synthetic packaged foods supplier.",
    },
    {
        "name": "Sai Enterprises",
        "account_ref": "TEST-1004",
        "account_label": "Primary synthetic bank account",
        "bank_name": "Demo Bank",
        "contact_name": "Anil Sharma",
        "phone": "+91-9000000004",
        "notes": "Synthetic FMCG distributor.",
    },
]

DEMO_PURCHASE_ORDERS = [
    ("PO-101", 0, 5000, "Toor Dal & Rice Bulk Pack", "25", "bags", "2026-12-28"),
    ("PO-102", 1, 3000, "Refined Sunflower Oil", "20", "tins", "2026-12-28"),
    ("PO-103", 2, 4000, "Wheat Flour (Atta) 10kg", "10", "bags", "2026-12-29"),
    ("PO-104", 3, 3500, "Assorted Biscuits & Snacks", "35", "cartons", "2026-12-30"),
    ("PO-105", 0, 6000, "Basmati Rice & Sugar Sack", "12", "sacks", "2026-12-31"),
    ("PO-106", 1, 4000, "Mustard & Groundnut Oil", "16", "cans", "2027-01-01"),
    ("PO-107", 2, 3000, "Spices & Pulses Crate", "15", "crates", "2027-01-02"),
    ("PO-108", 3, 1200, "Tea & Coffee Refill Pack", "12", "boxes", "2027-01-02"),
    ("PO-109", 0, 900, "Salt & Detergent Bundle", "9", "packs", "2027-01-03"),
]


def utc_now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")


def today_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")


def to_decimal(value: int | float | str | Decimal, label: str = "value") -> Decimal:
    if isinstance(value, bool):
        raise ValueError(f"Invalid {label}.")
    try:
        d = value if isinstance(value, Decimal) else Decimal(str(value).strip())
    except (InvalidOperation, ValueError, AttributeError) as exc:
        raise ValueError(f"Invalid numeric {label}.") from exc
    if not d.is_finite():
        raise ValueError(f"Invalid non-finite {label}.")
    return d


def quantize_qty(value: int | float | str | Decimal) -> Decimal:
    return to_decimal(value, "quantity").quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)


def fmt_qty(value: int | float | str | Decimal) -> str:
    d = quantize_qty(value).normalize()
    text = format(d, "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def rupees_to_paise(amount: int | float | str | Decimal) -> int:
    d = to_decimal(amount, "monetary amount")
    if d < 0:
        raise ValueError("Monetary amount cannot be negative.")
    return int((d * Decimal("100")).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def calc_line_total_paise(quantity: int | float | str | Decimal, unit_price_paise: int) -> int:
    q = quantize_qty(quantity)
    if q < 0:
        raise ValueError("Quantity cannot be negative.")
    p = int(unit_price_paise)
    if p < 0:
        raise ValueError("Unit price cannot be negative.")
    return int((q * Decimal(p)).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def paise_to_rupees(paise: int) -> int | float:
    if paise % 100 == 0:
        return paise // 100
    return float((Decimal(paise) / Decimal("100")).quantize(Decimal("0.01")))


def canonical_inv(inv_id: str) -> str:
    return norm(inv_id).replace("-", "")


def canonical_unit(unit: str | None) -> str:
    raw = str(unit or "").strip().lower()
    return _UNIT_ALIASES.get(raw, raw)


def canonical_product(name: str | None) -> str:
    return " ".join(norm(name or "").split())


def format_supplier_code(supplier_id: int) -> str:
    return f"SUP-{supplier_id:04d}"


def connect(db_path: Path | str = DEFAULT_DB_PATH) -> sqlite3.Connection:
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(path), timeout=8, isolation_level=None)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys = ON")
    con.execute("PRAGMA busy_timeout = 8000")
    try:
        con.execute("PRAGMA journal_mode = WAL")
    except sqlite3.OperationalError:
        pass
    return con


@contextmanager
def connection(db_path: Path | str = DEFAULT_DB_PATH) -> Iterator[Any]:
    if _is_postgres_target(db_path):
        url = str(db_path) if isinstance(db_path, str) and db_path.startswith(("postgresql://", "postgres://")) else get_database_url()
        assert url is not None
        with postgres_db.pg_connection(url) as pg_con:
            yield pg_con
        return
    con = connect(db_path)
    try:
        yield con
    finally:
        con.close()


@contextmanager
def transaction(db_path: Path | str = DEFAULT_DB_PATH) -> Iterator[Any]:
    if _is_postgres_target(db_path):
        url = str(db_path) if isinstance(db_path, str) and db_path.startswith(("postgresql://", "postgres://")) else get_database_url()
        assert url is not None
        with postgres_db.pg_transaction(url) as pg_con:
            yield pg_con
        return
    con = connect(db_path)
    try:
        con.execute("BEGIN IMMEDIATE")
        yield con
        con.execute("COMMIT")
    except Exception:
        if con.in_transaction:
            con.execute("ROLLBACK")
        raise
    finally:
        con.close()


def backup_database(
    db_path: Path | str = DEFAULT_DB_PATH,
    backup_dir: Path | str | None = None,
    reason: str = "pre-migration",
) -> Path | None:
    """Create a consistent SQLite backup using sqlite3's backup API."""
    src = Path(db_path)
    if not src.exists() or src.stat().st_size == 0:
        return None
    target_dir = Path(backup_dir) if backup_dir is not None else src.parent / "backups"
    target_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    dest = target_dir / f"{src.stem}.{reason}.{stamp}.sqlite3"
    counter = 1
    while dest.exists():
        dest = target_dir / f"{src.stem}.{reason}.{stamp}-{counter}.sqlite3"
        counter += 1
    src_con = sqlite3.connect(str(src), timeout=8)
    dst_con = sqlite3.connect(str(dest), timeout=8)
    try:
        src_con.backup(dst_con)
    finally:
        dst_con.close()
        src_con.close()
    return dest


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS schema_migrations (
    version INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    applied_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT NOT NULL UNIQUE COLLATE NOCASE,
    full_name TEXT NOT NULL,
    email TEXT UNIQUE COLLATE NOCASE,
    role TEXT NOT NULL DEFAULT 'owner' CHECK (role IN ('owner', 'manager', 'viewer')),
    is_active INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0, 1)),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);

CREATE TABLE IF NOT EXISTS shops (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    owner_id INTEGER NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
    name TEXT NOT NULL,
    slug TEXT NOT NULL UNIQUE COLLATE NOCASE,
    currency TEXT NOT NULL DEFAULT 'INR' CHECK (length(currency) = 3),
    approval_threshold_paise INTEGER NOT NULL DEFAULT 550000 CHECK (approval_threshold_paise >= 0),
    rent_reserve_paise INTEGER NOT NULL DEFAULT 300000 CHECK (rent_reserve_paise >= 0),
    reserve_protection_mode TEXT NOT NULL DEFAULT 'ADVISORY' CHECK (reserve_protection_mode IN ('ADVISORY', 'PROTECTED')),
    payment_provider TEXT NOT NULL DEFAULT 'LOCAL_SIMULATION' CHECK (payment_provider IN ('LOCAL_SIMULATION', 'RAZORPAYX_TEST')),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);

CREATE TABLE IF NOT EXISTS app_state (
    shop_id INTEGER PRIMARY KEY REFERENCES shops(id) ON DELETE CASCADE,
    version TEXT NOT NULL,
    baseline_json TEXT,
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);

CREATE TABLE IF NOT EXISTS suppliers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    shop_id INTEGER NOT NULL REFERENCES shops(id) ON DELETE CASCADE,
    supplier_code TEXT,
    name TEXT NOT NULL,
    normalized_name TEXT NOT NULL,
    contact_name TEXT,
    phone TEXT,
    email TEXT,
    address TEXT,
    gstin TEXT,
    verification_status TEXT NOT NULL DEFAULT 'unverified'
        CHECK (verification_status IN ('unverified', 'pending_verification', 'verified', 'rejected')),
    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'inactive', 'suspended')),
    is_demo INTEGER NOT NULL DEFAULT 0 CHECK (is_demo IN (0, 1)),
    notes TEXT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    UNIQUE (shop_id, normalized_name)
);

CREATE TABLE IF NOT EXISTS supplier_accounts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    supplier_id INTEGER NOT NULL REFERENCES suppliers(id) ON DELETE CASCADE,
    account_ref TEXT NOT NULL,
    account_label TEXT,
    bank_name TEXT,
    ifsc TEXT,
    upi_id TEXT,
    verification_status TEXT NOT NULL DEFAULT 'unverified'
        CHECK (verification_status IN ('unverified', 'pending_verification', 'verified', 'rejected')),
    independent_check_ref TEXT,
    independent_check_note TEXT,
    independent_checked_at TEXT,
    owner_confirmed_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
    owner_confirmed_at TEXT,
    owner_confirmation_note TEXT,
    is_trusted INTEGER NOT NULL DEFAULT 0 CHECK (is_trusted IN (0, 1)),
    is_primary INTEGER NOT NULL DEFAULT 1 CHECK (is_primary IN (0, 1)),
    verified_at TEXT,
    razorpay_contact_id TEXT,
    razorpay_fund_account_id TEXT,
    razorpay_mapping_status TEXT NOT NULL DEFAULT 'unlinked',
    razorpay_verification_status TEXT NOT NULL DEFAULT 'unverified',
    razorpay_verified_at TEXT,
    razorpay_owner_confirmed_at TEXT,
    razorpay_owner_confirmed_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
    razorpay_beneficiary_masked TEXT,
    is_demo INTEGER NOT NULL DEFAULT 0 CHECK (is_demo IN (0, 1)),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    UNIQUE (supplier_id, account_ref)
);

CREATE TABLE IF NOT EXISTS purchase_orders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    shop_id INTEGER NOT NULL REFERENCES shops(id) ON DELETE CASCADE,
    supplier_id INTEGER NOT NULL REFERENCES suppliers(id) ON DELETE RESTRICT,
    trusted_account_id INTEGER NOT NULL REFERENCES supplier_accounts(id) ON DELETE RESTRICT,
    po_number TEXT NOT NULL,
    total_paise INTEGER NOT NULL CHECK (total_paise > 0),
    status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'reserved', 'paid', 'cancelled')),
    order_date TEXT NOT NULL DEFAULT (strftime('%Y-%m-%d', 'now')),
    expected_date TEXT,
    notes TEXT,
    is_demo INTEGER NOT NULL DEFAULT 0 CHECK (is_demo IN (0, 1)),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    UNIQUE (shop_id, po_number)
);

CREATE TABLE IF NOT EXISTS order_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    purchase_order_id INTEGER NOT NULL REFERENCES purchase_orders(id) ON DELETE CASCADE,
    line_no INTEGER NOT NULL DEFAULT 1 CHECK (line_no > 0),
    item_name TEXT NOT NULL,
    description TEXT,
    sku TEXT,
    quantity REAL NOT NULL CHECK (quantity > 0),
    unit TEXT NOT NULL DEFAULT 'Piece',
    unit_price_paise INTEGER NOT NULL CHECK (unit_price_paise >= 0),
    line_total_paise INTEGER NOT NULL CHECK (line_total_paise >= 0),
    is_legacy_incomplete INTEGER NOT NULL DEFAULT 0 CHECK (is_legacy_incomplete IN (0, 1)),
    is_demo INTEGER NOT NULL DEFAULT 0 CHECK (is_demo IN (0, 1)),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    UNIQUE (purchase_order_id, line_no)
);

CREATE TABLE IF NOT EXISTS goods_received (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    shop_id INTEGER NOT NULL REFERENCES shops(id) ON DELETE CASCADE,
    purchase_order_id INTEGER NOT NULL REFERENCES purchase_orders(id) ON DELETE RESTRICT,
    order_item_id INTEGER REFERENCES order_items(id) ON DELETE SET NULL,
    grn_number TEXT NOT NULL,
    received_qty REAL NOT NULL CHECK (received_qty >= 0),
    condition TEXT NOT NULL DEFAULT 'accepted' CHECK (condition IN ('accepted', 'partial', 'damaged', 'rejected')),
    overall_status TEXT NOT NULL DEFAULT 'Fully Received'
        CHECK (overall_status IN ('Not Received', 'Partially Received', 'Fully Received', 'Rejected')),
    delivery_date TEXT,
    received_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
    received_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    notes TEXT,
    is_legacy_incomplete INTEGER NOT NULL DEFAULT 0 CHECK (is_legacy_incomplete IN (0, 1)),
    is_demo INTEGER NOT NULL DEFAULT 0 CHECK (is_demo IN (0, 1)),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    UNIQUE (shop_id, grn_number)
);

CREATE TABLE IF NOT EXISTS goods_received_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    goods_received_id INTEGER NOT NULL REFERENCES goods_received(id) ON DELETE CASCADE,
    purchase_order_id INTEGER NOT NULL REFERENCES purchase_orders(id) ON DELETE RESTRICT,
    order_item_id INTEGER NOT NULL REFERENCES order_items(id) ON DELETE RESTRICT,
    received_qty REAL NOT NULL CHECK (received_qty >= 0),
    damaged_qty REAL NOT NULL DEFAULT 0 CHECK (damaged_qty >= 0),
    accepted_qty REAL NOT NULL CHECK (accepted_qty >= 0),
    delivery_status TEXT NOT NULL
        CHECK (delivery_status IN ('Not Received', 'Partially Received', 'Fully Received', 'Rejected')),
    notes TEXT,
    is_demo INTEGER NOT NULL DEFAULT 0 CHECK (is_demo IN (0, 1)),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    CHECK (damaged_qty <= received_qty),
    UNIQUE (goods_received_id, order_item_id)
);

CREATE TABLE IF NOT EXISTS invoices (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    shop_id INTEGER NOT NULL REFERENCES shops(id) ON DELETE CASCADE,
    supplier_id INTEGER REFERENCES suppliers(id) ON DELETE SET NULL,
    purchase_order_id INTEGER REFERENCES purchase_orders(id) ON DELETE SET NULL,
    invoice_number TEXT NOT NULL,
    canonical_invoice_number TEXT NOT NULL,
    supplier_name_raw TEXT NOT NULL,
    po_number_raw TEXT NOT NULL,
    claimed_account_ref TEXT NOT NULL,
    amount_paise INTEGER NOT NULL CHECK (amount_paise >= 0),
    day_label TEXT NOT NULL DEFAULT 'Manual',
    status TEXT NOT NULL CHECK (status IN ('Paid', 'Review', 'Blocked', 'Rejected')),
    reason TEXT NOT NULL,
    action TEXT CHECK (action IN ('approve') OR action IS NULL),
    raw_text TEXT NOT NULL,
    errors_json TEXT NOT NULL DEFAULT '[]',
    suggestions_json TEXT NOT NULL DEFAULT '[]',
    matching_mode TEXT NOT NULL DEFAULT 'legacy_header'
        CHECK (matching_mode IN ('legacy_header', 'three_way', 'incomplete')),
    three_way_status TEXT NOT NULL DEFAULT 'not_evaluated'
        CHECK (three_way_status IN ('not_evaluated', 'matched', 'held', 'incomplete', 'header_only')),
    three_way_report_json TEXT NOT NULL DEFAULT '{}',
    is_legacy_incomplete INTEGER NOT NULL DEFAULT 0 CHECK (is_legacy_incomplete IN (0, 1)),
    source TEXT NOT NULL DEFAULT 'manual' CHECK (source IN ('manual', 'sample_week', 'api', 'legacy_migration')),
    document_id INTEGER REFERENCES invoice_documents(id) ON DELETE SET NULL,
    extraction_method TEXT,
    invoice_date TEXT,
    currency TEXT NOT NULL DEFAULT 'INR',
    subtotal_paise INTEGER,
    tax_paise INTEGER,
    discount_paise INTEGER,
    extracted_json TEXT NOT NULL DEFAULT '{}',
    calculated_json TEXT NOT NULL DEFAULT '{}',
    uncertain_fields_json TEXT NOT NULL DEFAULT '[]',
    checks_json TEXT NOT NULL DEFAULT '[]',
    final_decision_label TEXT,
    has_corrections INTEGER NOT NULL DEFAULT 0 CHECK (has_corrections IN (0, 1)),
    is_demo INTEGER NOT NULL DEFAULT 0 CHECK (is_demo IN (0, 1)),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);

CREATE TABLE IF NOT EXISTS invoice_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    invoice_id INTEGER NOT NULL REFERENCES invoices(id) ON DELETE CASCADE,
    order_item_id INTEGER REFERENCES order_items(id) ON DELETE SET NULL,
    line_no INTEGER NOT NULL DEFAULT 1 CHECK (line_no > 0),
    item_name TEXT NOT NULL,
    normalized_item_name TEXT,
    description TEXT,
    quantity REAL NOT NULL CHECK (quantity > 0),
    unit TEXT NOT NULL DEFAULT 'Piece',
    unit_price_paise INTEGER NOT NULL CHECK (unit_price_paise >= 0),
    line_total_paise INTEGER NOT NULL CHECK (line_total_paise >= 0),
    match_status TEXT NOT NULL DEFAULT 'unmatched'
        CHECK (match_status IN ('matched', 'mismatch', 'unmatched', 'partial_delivery', 'price_mismatch', 'qty_exceeded', 'not_received', 'missing_data')),
    match_note TEXT,
    is_demo INTEGER NOT NULL DEFAULT 0 CHECK (is_demo IN (0, 1)),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    UNIQUE (invoice_id, line_no)
);

CREATE TABLE IF NOT EXISTS payments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    shop_id INTEGER NOT NULL REFERENCES shops(id) ON DELETE CASCADE,
    invoice_id INTEGER NOT NULL REFERENCES invoices(id) ON DELETE RESTRICT,
    purchase_order_id INTEGER NOT NULL REFERENCES purchase_orders(id) ON DELETE RESTRICT,
    supplier_id INTEGER NOT NULL REFERENCES suppliers(id) ON DELETE RESTRICT,
    trusted_account_id INTEGER NOT NULL REFERENCES supplier_accounts(id) ON DELETE RESTRICT,
    payment_ref TEXT NOT NULL UNIQUE,
    provider TEXT NOT NULL DEFAULT 'LOCAL_SIMULATION' CHECK (provider IN ('LOCAL_SIMULATION', 'RAZORPAYX_TEST')),
    beneficiary_id TEXT,
    transfer_id TEXT UNIQUE,
    razorpay_payout_id TEXT UNIQUE,
    idempotency_key TEXT UNIQUE,
    reference_id TEXT UNIQUE,
    payment_mode TEXT,
    beneficiary_snapshot_json TEXT,
    amount_paise INTEGER NOT NULL CHECK (amount_paise > 0),
    currency TEXT NOT NULL DEFAULT 'INR',
    account_ref_snapshot TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'simulated_paid' CHECK (status IN ('simulated_paid', 'processing', 'succeeded', 'failed', 'reversed')),
    provider_status TEXT,
    status_code TEXT,
    transaction_reference TEXT,
    failure_reason TEXT,
    approved_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
    is_demo INTEGER NOT NULL DEFAULT 0 CHECK (is_demo IN (0, 1)),
    paid_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    reconciled_at TEXT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    updated_at TEXT
);

CREATE TABLE IF NOT EXISTS budgets (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    shop_id INTEGER NOT NULL REFERENCES shops(id) ON DELETE CASCADE,
    period_type TEXT NOT NULL DEFAULT 'weekly' CHECK (period_type IN ('daily', 'weekly', 'monthly')),
    period_start TEXT NOT NULL,
    period_end TEXT NOT NULL,
    limit_paise INTEGER NOT NULL CHECK (limit_paise >= 0),
    approval_threshold_paise INTEGER NOT NULL DEFAULT 550000 CHECK (approval_threshold_paise >= 0),
    reserve_target_paise INTEGER NOT NULL DEFAULT 300000 CHECK (reserve_target_paise >= 0),
    reserve_protection_mode TEXT NOT NULL DEFAULT 'ADVISORY' CHECK (reserve_protection_mode IN ('ADVISORY', 'PROTECTED')),
    is_active INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0, 1)),
    is_demo INTEGER NOT NULL DEFAULT 0 CHECK (is_demo IN (0, 1)),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    CHECK (period_end >= period_start),
    UNIQUE (shop_id, period_type, period_start, period_end)
);

CREATE TABLE IF NOT EXISTS approvals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    shop_id INTEGER NOT NULL REFERENCES shops(id) ON DELETE CASCADE,
    invoice_id INTEGER NOT NULL REFERENCES invoices(id) ON DELETE CASCADE,
    requested_amount_paise INTEGER NOT NULL CHECK (requested_amount_paise > 0),
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'approved', 'rejected', 'cancelled')),
    reason TEXT NOT NULL,
    approval_reason TEXT DEFAULT 'above_threshold',
    reserve_shortage_paise INTEGER NOT NULL DEFAULT 0,
    reserve_override_acknowledged INTEGER NOT NULL DEFAULT 0 CHECK (reserve_override_acknowledged IN (0, 1)),
    decision_note TEXT,
    decided_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
    requested_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    decided_at TEXT,
    is_demo INTEGER NOT NULL DEFAULT 0 CHECK (is_demo IN (0, 1)),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);

CREATE TABLE IF NOT EXISTS audit_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    shop_id INTEGER NOT NULL REFERENCES shops(id) ON DELETE CASCADE,
    invoice_id INTEGER REFERENCES invoices(id) ON DELETE SET NULL,
    purchase_order_id INTEGER REFERENCES purchase_orders(id) ON DELETE SET NULL,
    payment_id INTEGER REFERENCES payments(id) ON DELETE SET NULL,
    actor_user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
    event_type TEXT NOT NULL,
    day_label TEXT NOT NULL DEFAULT '',
    invoice_number TEXT NOT NULL DEFAULT '',
    amount_paise INTEGER NOT NULL DEFAULT 0 CHECK (amount_paise >= 0),
    decision TEXT NOT NULL,
    reason TEXT NOT NULL,
    metadata_json TEXT NOT NULL DEFAULT '{}',
    is_demo INTEGER NOT NULL DEFAULT 0 CHECK (is_demo IN (0, 1)),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);

CREATE TABLE IF NOT EXISTS invoice_documents (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    shop_id INTEGER NOT NULL REFERENCES shops(id) ON DELETE CASCADE,
    invoice_id INTEGER REFERENCES invoices(id) ON DELETE SET NULL,
    original_filename TEXT NOT NULL,
    stored_filename TEXT NOT NULL UNIQUE,
    mime_type TEXT NOT NULL,
    size_bytes INTEGER NOT NULL CHECK (size_bytes > 0),
    sha256 TEXT NOT NULL,
    page_count INTEGER NOT NULL DEFAULT 1 CHECK (page_count > 0),
    extraction_method TEXT NOT NULL,
    extracted_json TEXT NOT NULL DEFAULT '{}',
    calculated_json TEXT NOT NULL DEFAULT '{}',
    uncertain_fields_json TEXT NOT NULL DEFAULT '[]',
    warnings_json TEXT NOT NULL DEFAULT '[]',
    consent_given INTEGER NOT NULL DEFAULT 0 CHECK (consent_given IN (0, 1)),
    is_demo INTEGER NOT NULL DEFAULT 0 CHECK (is_demo IN (0, 1)),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);

CREATE TABLE IF NOT EXISTS invoice_corrections (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    shop_id INTEGER NOT NULL REFERENCES shops(id) ON DELETE CASCADE,
    invoice_id INTEGER NOT NULL REFERENCES invoices(id) ON DELETE CASCADE,
    document_id INTEGER REFERENCES invoice_documents(id) ON DELETE SET NULL,
    field_name TEXT NOT NULL,
    original_value TEXT,
    corrected_value TEXT,
    reason TEXT NOT NULL,
    is_sensitive INTEGER NOT NULL DEFAULT 0 CHECK (is_sensitive IN (0, 1)),
    corrected_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);

CREATE INDEX IF NOT EXISTS idx_invoice_documents_shop ON invoice_documents(shop_id, created_at);
CREATE INDEX IF NOT EXISTS idx_invoice_documents_invoice ON invoice_documents(invoice_id);
CREATE INDEX IF NOT EXISTS idx_invoice_corrections_invoice ON invoice_corrections(invoice_id, created_at);

CREATE INDEX IF NOT EXISTS idx_suppliers_shop_status ON suppliers(shop_id, status);
CREATE INDEX IF NOT EXISTS idx_supplier_accounts_supplier ON supplier_accounts(supplier_id, is_trusted);
CREATE UNIQUE INDEX IF NOT EXISTS idx_supplier_accounts_primary
    ON supplier_accounts(supplier_id) WHERE is_primary = 1 AND is_trusted = 1;
CREATE INDEX IF NOT EXISTS idx_purchase_orders_shop_status ON purchase_orders(shop_id, status);
CREATE INDEX IF NOT EXISTS idx_purchase_orders_supplier ON purchase_orders(supplier_id);
CREATE INDEX IF NOT EXISTS idx_order_items_po ON order_items(purchase_order_id);
CREATE INDEX IF NOT EXISTS idx_goods_received_po ON goods_received(purchase_order_id);
CREATE INDEX IF NOT EXISTS idx_grn_items_grn ON goods_received_items(goods_received_id);
CREATE INDEX IF NOT EXISTS idx_grn_items_po_item ON goods_received_items(order_item_id);
CREATE INDEX IF NOT EXISTS idx_invoices_shop_status ON invoices(shop_id, status);
CREATE INDEX IF NOT EXISTS idx_invoices_supplier_canon
    ON invoices(shop_id, supplier_name_raw, canonical_invoice_number);
CREATE INDEX IF NOT EXISTS idx_invoices_po ON invoices(purchase_order_id);
CREATE INDEX IF NOT EXISTS idx_invoices_demo ON invoices(shop_id, is_demo);
CREATE INDEX IF NOT EXISTS idx_invoice_items_invoice ON invoice_items(invoice_id);
CREATE INDEX IF NOT EXISTS idx_invoice_items_po_item ON invoice_items(order_item_id);
CREATE INDEX IF NOT EXISTS idx_payments_shop_paid_at ON payments(shop_id, paid_at);
CREATE UNIQUE INDEX IF NOT EXISTS idx_payments_unique_active_po
    ON payments(purchase_order_id) WHERE status IN ('simulated_paid', 'processing', 'succeeded');
CREATE UNIQUE INDEX IF NOT EXISTS idx_payments_unique_active_invoice
    ON payments(invoice_id) WHERE status IN ('simulated_paid', 'processing', 'succeeded');
CREATE UNIQUE INDEX IF NOT EXISTS idx_supplier_accounts_rzp_fa
    ON supplier_accounts(razorpay_fund_account_id) WHERE razorpay_fund_account_id IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS idx_budgets_active_weekly
    ON budgets(shop_id) WHERE is_active = 1 AND period_type = 'weekly';
CREATE INDEX IF NOT EXISTS idx_approvals_shop_status ON approvals(shop_id, status);
CREATE UNIQUE INDEX IF NOT EXISTS idx_approvals_unique_pending_invoice
    ON approvals(invoice_id) WHERE status = 'pending';
CREATE INDEX IF NOT EXISTS idx_audit_logs_shop_created ON audit_logs(shop_id, created_at);
CREATE INDEX IF NOT EXISTS idx_audit_logs_invoice ON audit_logs(invoice_id);
CREATE TABLE IF NOT EXISTS evaluation_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    shop_id INTEGER NOT NULL REFERENCES shops(id) ON DELETE CASCADE,
    dataset_id TEXT NOT NULL,
    dataset_version TEXT NOT NULL,
    budget_limit_paise INTEGER NOT NULL,
    approval_threshold_paise INTEGER NOT NULL,
    reserve_target_paise INTEGER NOT NULL,
    provider_used TEXT NOT NULL,
    metrics_json TEXT NOT NULL,
    scenarios_json TEXT NOT NULL,
    started_at TEXT NOT NULL,
    completed_at TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);

CREATE TABLE IF NOT EXISTS evaluation_manual_sessions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    shop_id INTEGER NOT NULL REFERENCES shops(id) ON DELETE CASCADE,
    dataset_id TEXT NOT NULL,
    dataset_version TEXT NOT NULL,
    reviewer_name TEXT NOT NULL DEFAULT 'Human Reviewer',
    answers_json TEXT NOT NULL,
    metrics_json TEXT NOT NULL,
    scenarios_json TEXT NOT NULL,
    started_at TEXT NOT NULL,
    completed_at TEXT NOT NULL,
    duration_seconds INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);

CREATE TABLE IF NOT EXISTS invoice_annotations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    shop_id INTEGER NOT NULL REFERENCES shops(id) ON DELETE CASCADE,
    invoice_id INTEGER NOT NULL UNIQUE REFERENCES invoices(id) ON DELETE CASCADE,
    expected_decision TEXT NOT NULL CHECK (expected_decision IN ('Pay', 'Block', 'Hold', 'Approve')),
    notes TEXT,
    annotated_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);

CREATE INDEX IF NOT EXISTS idx_audit_logs_event ON audit_logs(event_type);
"""


def _table_exists(con: sqlite3.Connection, table_name: str) -> bool:
    row = con.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (table_name,),
    ).fetchone()
    return row is not None


def _table_columns(con: sqlite3.Connection, table_name: str) -> set[str]:
    return {str(r["name"]) for r in con.execute(f"PRAGMA table_info({table_name})").fetchall()}


def _add_column_if_missing(con: sqlite3.Connection, table: str, column: str, definition: str) -> bool:
    if column not in _table_columns(con, table):
        con.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")
        return True
    return False


def _applied_migrations(con: sqlite3.Connection) -> set[int]:
    if not _table_exists(con, "schema_migrations"):
        return set()
    rows = con.execute("SELECT version FROM schema_migrations").fetchall()
    return {int(r["version"]) for r in rows}


def _execute_sql_script(con: sqlite3.Connection, script: str) -> None:
    """Execute multiple SQL statements while staying inside the active transaction."""
    buf: list[str] = []
    for line in script.splitlines():
        buf.append(line)
        candidate = "\n".join(buf).strip()
        if candidate and sqlite3.complete_statement(candidate):
            con.execute(candidate)
            buf.clear()
    remainder = "\n".join(buf).strip()
    if remainder:
        con.execute(remainder)


def _seed_demo_foundation(con: sqlite3.Connection, now: str) -> tuple[int, int]:
    """Idempotently seed default owner, shop, synthetic suppliers, POs, items, demo GRNs, and budget."""
    con.execute(
        """
        INSERT OR IGNORE INTO users (username, full_name, email, role, is_active, created_at, updated_at)
        VALUES (?, ?, ?, ?, 1, ?, ?)
        """,
        (
            DEMO_OWNER["username"],
            DEMO_OWNER["full_name"],
            DEMO_OWNER["email"],
            DEMO_OWNER["role"],
            now,
            now,
        ),
    )
    owner_id = int(
        con.execute("SELECT id FROM users WHERE username = ?", (DEMO_OWNER["username"],)).fetchone()["id"]
    )

    con.execute(
        """
        INSERT OR IGNORE INTO shops
            (owner_id, name, slug, currency, approval_threshold_paise, rent_reserve_paise, created_at, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            owner_id,
            DEMO_SHOP["name"],
            DEMO_SHOP["slug"],
            DEMO_SHOP["currency"],
            DEMO_SHOP["approval_threshold_paise"],
            DEMO_SHOP["rent_reserve_paise"],
            now,
            now,
        ),
    )
    shop_id = int(
        con.execute("SELECT id FROM shops WHERE slug = ?", (DEMO_SHOP["slug"],)).fetchone()["id"]
    )

    con.execute(
        """
        INSERT OR IGNORE INTO app_state (shop_id, version, baseline_json, updated_at)
        VALUES (?, ?, NULL, ?)
        """,
        (shop_id, uuid.uuid4().hex, now),
    )

    supplier_ids: list[int] = []
    account_ids: list[int] = []
    for s in DEMO_SUPPLIERS:
        nname = norm(s["name"])
        con.execute(
            """
            INSERT OR IGNORE INTO suppliers
                (shop_id, name, normalized_name, contact_name, phone, verification_status, status, is_demo, notes, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, 'verified', 'active', 1, ?, ?, ?)
            """,
            (shop_id, s["name"], nname, s["contact_name"], s["phone"], s["notes"], now, now),
        )
        sup_id = int(
            con.execute(
                "SELECT id FROM suppliers WHERE shop_id = ? AND normalized_name = ?",
                (shop_id, nname),
            ).fetchone()["id"]
        )
        con.execute(
            "UPDATE suppliers SET supplier_code = COALESCE(supplier_code, ?) WHERE id = ?",
            (format_supplier_code(sup_id), sup_id),
        )
        supplier_ids.append(sup_id)

        con.execute(
            """
            INSERT OR IGNORE INTO supplier_accounts
                (supplier_id, account_ref, account_label, bank_name,
                 verification_status, independent_check_ref, independent_checked_at,
                 owner_confirmed_by, owner_confirmed_at, owner_confirmation_note,
                 is_trusted, is_primary, verified_at, is_demo, created_at, updated_at)
            VALUES (?, ?, ?, ?, 'verified', 'DEMO-SEED-CHECK', ?, ?, ?, 'Synthetic demo account.', 1, 1, ?, 1, ?, ?)
            """,
            (sup_id, s["account_ref"], s["account_label"], s["bank_name"], now, owner_id, now, now, now, now),
        )
        acc_id = int(
            con.execute(
                "SELECT id FROM supplier_accounts WHERE supplier_id = ? AND account_ref = ?",
                (sup_id, s["account_ref"]),
            ).fetchone()["id"]
        )
        account_ids.append(acc_id)

    for po_number, sup_idx, amount_inr, item_name, qty_str, unit, order_date in DEMO_PURCHASE_ORDERS:
        sup_id = supplier_ids[sup_idx]
        acc_id = account_ids[sup_idx]
        total_paise = rupees_to_paise(amount_inr)
        con.execute(
            """
            INSERT OR IGNORE INTO purchase_orders
                (shop_id, supplier_id, trusted_account_id, po_number, total_paise, status, order_date, is_demo, notes, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, 'open', ?, 1, 'Migrated synthetic sample purchase order.', ?, ?)
            """,
            (shop_id, sup_id, acc_id, po_number, total_paise, order_date, now, now),
        )
        po_id = int(
            con.execute(
                "SELECT id FROM purchase_orders WHERE shop_id = ? AND po_number = ?",
                (shop_id, po_number),
            ).fetchone()["id"]
        )

        qty = float(quantize_qty(qty_str))
        unit_price_paise = int((Decimal(total_paise) / quantize_qty(qty_str)).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
        con.execute(
            """
            INSERT OR IGNORE INTO order_items
                (purchase_order_id, line_no, item_name, quantity, unit, unit_price_paise, line_total_paise, is_legacy_incomplete, is_demo, created_at, updated_at)
            VALUES (?, 1, ?, ?, ?, ?, ?, 0, 1, ?, ?)
            """,
            (po_id, item_name, qty, unit, unit_price_paise, total_paise, now, now),
        )
        item_row = con.execute(
            "SELECT id FROM order_items WHERE purchase_order_id = ? AND line_no = 1",
            (po_id,),
        ).fetchone()
        item_id = int(item_row["id"]) if item_row else None

        grn_number = f"GRN-{po_number.replace('PO-', '')}"
        con.execute(
            """
            INSERT OR IGNORE INTO goods_received
                (shop_id, purchase_order_id, order_item_id, grn_number, received_qty, condition,
                 overall_status, delivery_date, received_by, received_at, notes, is_legacy_incomplete, is_demo, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, 'accepted', 'Fully Received', ?, ?, ?, 'Synthetic demo goods receipt.', 0, 1, ?, ?)
            """,
            (shop_id, po_id, item_id, grn_number, qty, order_date, owner_id, now, now, now),
        )
        if item_id is not None:
            grn_row = con.execute(
                "SELECT id FROM goods_received WHERE shop_id = ? AND grn_number = ?",
                (shop_id, grn_number),
            ).fetchone()
            if grn_row:
                con.execute(
                    """
                    INSERT OR IGNORE INTO goods_received_items
                        (goods_received_id, purchase_order_id, order_item_id,
                         received_qty, damaged_qty, accepted_qty, delivery_status, notes, is_demo, created_at)
                    VALUES (?, ?, ?, ?, 0, ?, 'Fully Received', 'Synthetic demo goods receipt.', 1, ?)
                    """,
                    (int(grn_row["id"]), po_id, item_id, qty, qty, now),
                )

    existing_active_budget = con.execute(
        "SELECT id FROM budgets WHERE shop_id = ? AND period_type = 'weekly' AND is_active = 1",
        (shop_id,),
    ).fetchone()
    if not existing_active_budget:
        con.execute(
            """
            INSERT OR IGNORE INTO budgets
                (shop_id, period_type, period_start, period_end, limit_paise, approval_threshold_paise, reserve_target_paise, is_active, is_demo, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, 1, 1, ?, ?)
            """,
            (
                shop_id,
                DEMO_BUDGET["period_type"],
                DEMO_BUDGET["period_start"],
                DEMO_BUDGET["period_end"],
                DEMO_BUDGET["limit_paise"],
                DEMO_BUDGET["approval_threshold_paise"],
                DEMO_BUDGET["reserve_target_paise"],
                now,
                now,
            ),
        )

    return owner_id, shop_id


def _migrate_legacy_shop_table(con: sqlite3.Connection, owner_id: int, shop_id: int, now: str) -> dict[str, int]:
    """Migrate legacy JSON blob from `shop` table into normalized tables without duplicates."""
    stats = {"invoices": 0, "payments": 0, "approvals": 0, "audit_logs": 0, "skipped": 0}
    if not _table_exists(con, "shop"):
        return stats
    row = con.execute("SELECT data FROM shop WHERE id = 1").fetchone()
    if not row or not row[0]:
        return stats

    legacy = json.loads(row[0])
    limit_inr = legacy.get("limit")
    if isinstance(limit_inr, (int, float)) and limit_inr >= 0:
        con.execute(
            "UPDATE budgets SET limit_paise = ?, updated_at = ? WHERE shop_id = ? AND period_type = 'weekly' AND is_active = 1",
            (rupees_to_paise(limit_inr), now, shop_id),
        )

    baseline = legacy.get("baseline")
    version = legacy.get("version") or uuid.uuid4().hex
    con.execute(
        """
        UPDATE app_state
        SET version = ?, baseline_json = ?, updated_at = ?
        WHERE shop_id = ?
        """,
        (str(version), json.dumps(baseline) if baseline is not None else None, now, shop_id),
    )

    sup_map = {
        r["normalized_name"]: int(r["id"])
        for r in con.execute("SELECT id, normalized_name FROM suppliers WHERE shop_id = ?", (shop_id,)).fetchall()
    }
    po_map = {
        r["po_number"]: dict(r)
        for r in con.execute(
            """
            SELECT po.id, po.po_number, po.supplier_id, po.trusted_account_id,
                   po.total_paise, sa.account_ref
            FROM purchase_orders po
            JOIN supplier_accounts sa ON sa.id = po.trusted_account_id
            WHERE po.shop_id = ?
            """,
            (shop_id,),
        ).fetchall()
    }

    paid_po_invoice_id: dict[str, int] = {}
    invoice_ids_by_num: list[tuple[str, int, int | None]] = []
    legacy_rows = legacy.get("rows") or []
    legacy_logs = legacy.get("log") or []

    for idx, inv in enumerate(legacy_rows):
        inv_id_str = norm(inv.get("id") or "")
        sup_raw = norm(inv.get("supplier") or "")
        po_raw = norm(inv.get("po") or "")
        acc_raw = norm(inv.get("account") or "")
        raw_text = str(inv.get("raw") or "")
        day_label = str(inv.get("day") or "Manual")
        amount_paise = rupees_to_paise(inv.get("amount") or 0)
        status = inv.get("status") if inv.get("status") in ("Paid", "Review", "Blocked", "Rejected") else "Review"
        reason = str(inv.get("reason") or "")
        action = "approve" if inv.get("action") == "approve" else None
        errors_json = json.dumps(inv.get("errors") or [])
        suggestions_json = json.dumps(inv.get("suggestions") or [])
        ts = legacy_logs[idx][0] if idx < len(legacy_logs) and legacy_logs[idx] else now

        existing_inv = con.execute(
            """
            SELECT id FROM invoices
            WHERE shop_id = ? AND source = 'legacy_migration'
              AND invoice_number = ? AND day_label = ? AND raw_text = ?
            """,
            (shop_id, inv_id_str, day_label, raw_text),
        ).fetchone()
        if existing_inv:
            inv_pk = int(existing_inv["id"])
            stats["skipped"] += 1
        else:
            sup_id = sup_map.get(sup_raw)
            po_info = po_map.get(po_raw)
            po_id = int(po_info["id"]) if po_info and po_info["supplier_id"] == sup_id else None
            cur = con.execute(
                """
                INSERT INTO invoices (
                    shop_id, supplier_id, purchase_order_id,
                    invoice_number, canonical_invoice_number,
                    supplier_name_raw, po_number_raw, claimed_account_ref,
                    amount_paise, day_label, status, reason, action,
                    raw_text, errors_json, suggestions_json,
                    matching_mode, three_way_status, three_way_report_json, is_legacy_incomplete,
                    source, is_demo, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'legacy_header', 'header_only', '{}', 1, 'legacy_migration', 0, ?, ?)
                """,
                (
                    shop_id, sup_id, po_id, inv_id_str, canonical_inv(inv_id_str),
                    sup_raw, po_raw, acc_raw, amount_paise, day_label, status, reason, action,
                    raw_text, errors_json, suggestions_json, ts, ts,
                ),
            )
            inv_pk = int(cur.lastrowid)
            stats["invoices"] += 1

            if status == "Review" and action == "approve":
                con.execute(
                    """
                    INSERT OR IGNORE INTO approvals
                        (shop_id, invoice_id, requested_amount_paise, status, reason, requested_at, is_demo, created_at, updated_at)
                    VALUES (?, ?, ?, 'pending', ?, ?, 0, ?, ?)
                    """,
                    (shop_id, inv_pk, amount_paise, reason, ts, ts, ts),
                )
                stats["approvals"] += 1
                if po_id is not None:
                    con.execute(
                        "UPDATE purchase_orders SET status = 'reserved', updated_at = ? WHERE id = ? AND status = 'open'",
                        (ts, po_id),
                    )

        po_info = po_map.get(po_raw)
        po_id_ref = int(po_info["id"]) if po_info else None
        invoice_ids_by_num.append((inv_id_str, inv_pk, po_id_ref))
        if status == "Paid" and po_raw:
            paid_po_invoice_id[po_raw] = inv_pk

    legacy_ledger = legacy.get("ledger") or []
    payment_id_by_po: dict[str, int] = {}
    for entry in legacy_ledger:
        ref = str(entry.get("ref") or "").strip()
        po_num = norm(entry.get("po") or "")
        amount_paise = rupees_to_paise(entry.get("amount") or 0)
        if not ref or not po_num:
            continue
        existing_pay = con.execute("SELECT id FROM payments WHERE payment_ref = ?", (ref,)).fetchone()
        if existing_pay:
            payment_id_by_po[po_num] = int(existing_pay["id"])
            continue
        po_info = po_map.get(po_num)
        inv_pk = paid_po_invoice_id.get(po_num)
        if not po_info or inv_pk is None:
            continue
        inv_row = con.execute("SELECT created_at FROM invoices WHERE id = ?", (inv_pk,)).fetchone()
        ts = inv_row["created_at"] if inv_row else now
        cur = con.execute(
            """
            INSERT INTO payments (
                shop_id, invoice_id, purchase_order_id, supplier_id, trusted_account_id,
                payment_ref, amount_paise, account_ref_snapshot, status,
                approved_by, is_demo, paid_at, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'simulated_paid', ?, 0, ?, ?)
            """,
            (
                shop_id, inv_pk, int(po_info["id"]), int(po_info["supplier_id"]),
                int(po_info["trusted_account_id"]), ref, amount_paise, po_info["account_ref"],
                owner_id, ts, ts,
            ),
        )
        payment_id_by_po[po_num] = int(cur.lastrowid)
        con.execute("UPDATE purchase_orders SET status = 'paid', updated_at = ? WHERE id = ?", (ts, int(po_info["id"])))
        stats["payments"] += 1

    for idx, entry in enumerate(legacy_logs):
        if not isinstance(entry, list) or len(entry) < 6:
            continue
        ts, day_label, inv_num, amount_inr, decision, reason = entry[:6]
        inv_num_norm = norm(inv_num or "")
        amount_paise = rupees_to_paise(amount_inr or 0)
        exists = con.execute(
            """
            SELECT 1 FROM audit_logs
            WHERE shop_id = ? AND event_type = 'invoice_decision'
              AND created_at = ? AND day_label = ? AND invoice_number = ?
              AND decision = ? AND reason = ?
            """,
            (shop_id, str(ts), str(day_label), inv_num_norm, str(decision), str(reason)),
        ).fetchone()
        if exists:
            continue
        inv_pk = None
        po_id_ref = None
        if idx < len(invoice_ids_by_num) and invoice_ids_by_num[idx][0] == inv_num_norm:
            inv_pk = invoice_ids_by_num[idx][1]
            po_id_ref = invoice_ids_by_num[idx][2]
        payment_id = None
        if decision == "Paid" and po_id_ref is not None:
            for pnum, pinfo in po_map.items():
                if int(pinfo["id"]) == po_id_ref:
                    payment_id = payment_id_by_po.get(pnum)
                    break
        con.execute(
            """
            INSERT INTO audit_logs (
                shop_id, invoice_id, purchase_order_id, payment_id, actor_user_id,
                event_type, day_label, invoice_number, amount_paise, decision, reason,
                metadata_json, is_demo, created_at
            ) VALUES (?, ?, ?, ?, ?, 'invoice_decision', ?, ?, ?, ?, ?, ?, 0, ?)
            """,
            (
                shop_id, inv_pk, po_id_ref, payment_id, owner_id,
                str(day_label), inv_num_norm, amount_paise, str(decision), str(reason),
                json.dumps({"source": "legacy_migration"}), str(ts),
            ),
        )
        stats["audit_logs"] += 1

    log_audit(
        con,
        shop_id,
        actor_user_id=owner_id,
        event_type="migration",
        day_label="System",
        decision="Migrated",
        reason=(
            f"Migrated legacy shop data: {stats['invoices']} invoices, "
            f"{stats['payments']} payments, {stats['approvals']} approvals, "
            f"{stats['audit_logs']} audit entries."
        ),
        metadata=stats,
        is_demo=0,
        created_at=now,
    )
    return stats


def _apply_migration_v3(con: sqlite3.Connection, owner_id: int, shop_id: int, now: str) -> dict[str, int]:
    """Non-destructive v3 migration: supplier verification, product-level GRNs, three-way match columns.

    Does NOT invent quantities, units, or products for historical/legacy records.
    """
    stats = {
        "supplier_codes_assigned": 0,
        "accounts_backfilled": 0,
        "grn_items_backfilled": 0,
        "grn_marked_incomplete": 0,
        "invoices_marked_incomplete": 0,
    }

    # 1. Supplier columns
    _add_column_if_missing(con, "suppliers", "supplier_code", "TEXT")
    _add_column_if_missing(con, "suppliers", "address", "TEXT")
    _add_column_if_missing(con, "suppliers", "verification_status", "TEXT NOT NULL DEFAULT 'unverified'")
    con.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_suppliers_code ON suppliers(supplier_code) WHERE supplier_code IS NOT NULL")

    # 2. Supplier account verification workflow columns
    _add_column_if_missing(con, "supplier_accounts", "verification_status", "TEXT NOT NULL DEFAULT 'unverified'")
    _add_column_if_missing(con, "supplier_accounts", "independent_check_ref", "TEXT")
    _add_column_if_missing(con, "supplier_accounts", "independent_check_note", "TEXT")
    _add_column_if_missing(con, "supplier_accounts", "independent_checked_at", "TEXT")
    _add_column_if_missing(con, "supplier_accounts", "owner_confirmed_by", "INTEGER REFERENCES users(id) ON DELETE SET NULL")
    _add_column_if_missing(con, "supplier_accounts", "owner_confirmed_at", "TEXT")
    _add_column_if_missing(con, "supplier_accounts", "owner_confirmation_note", "TEXT")

    # Backfill supplier codes & verification status for existing trusted accounts (preserving working records)
    for sup in con.execute("SELECT id, supplier_code FROM suppliers").fetchall():
        if not sup["supplier_code"]:
            con.execute(
                "UPDATE suppliers SET supplier_code = ?, updated_at = ? WHERE id = ?",
                (format_supplier_code(int(sup["id"])), now, int(sup["id"])),
            )
            stats["supplier_codes_assigned"] += 1

    cur = con.execute(
        """
        UPDATE supplier_accounts
        SET verification_status = 'verified',
            owner_confirmed_by = COALESCE(owner_confirmed_by, ?),
            owner_confirmed_at = COALESCE(owner_confirmed_at, verified_at, ?),
            owner_confirmation_note = COALESCE(owner_confirmation_note, 'Pre-v3 trusted account preserved during migration.')
        WHERE is_trusted = 1 AND verification_status = 'unverified'
        """,
        (owner_id, now),
    )
    stats["accounts_backfilled"] = cur.rowcount

    con.execute(
        """
        UPDATE suppliers
        SET verification_status = CASE
            WHEN EXISTS (
                SELECT 1 FROM supplier_accounts sa
                WHERE sa.supplier_id = suppliers.id AND sa.is_trusted = 1 AND sa.verification_status = 'verified'
            ) THEN 'verified'
            ELSE 'unverified'
        END
        """
    )

    # 3. Order items optional description + incomplete marker
    _add_column_if_missing(con, "order_items", "description", "TEXT")
    _add_column_if_missing(con, "order_items", "is_legacy_incomplete", "INTEGER NOT NULL DEFAULT 0")

    # 4. Goods received header columns + goods_received_items table
    _add_column_if_missing(con, "goods_received", "overall_status", "TEXT NOT NULL DEFAULT 'Fully Received'")
    _add_column_if_missing(con, "goods_received", "delivery_date", "TEXT")
    _add_column_if_missing(con, "goods_received", "is_legacy_incomplete", "INTEGER NOT NULL DEFAULT 0")
    _add_column_if_missing(con, "goods_received", "updated_at", "TEXT")

    con.execute(
        """
        CREATE TABLE IF NOT EXISTS goods_received_items (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            goods_received_id INTEGER NOT NULL REFERENCES goods_received(id) ON DELETE CASCADE,
            purchase_order_id INTEGER NOT NULL REFERENCES purchase_orders(id) ON DELETE RESTRICT,
            order_item_id INTEGER NOT NULL REFERENCES order_items(id) ON DELETE RESTRICT,
            received_qty REAL NOT NULL CHECK (received_qty >= 0),
            damaged_qty REAL NOT NULL DEFAULT 0 CHECK (damaged_qty >= 0),
            accepted_qty REAL NOT NULL CHECK (accepted_qty >= 0),
            delivery_status TEXT NOT NULL
                CHECK (delivery_status IN ('Not Received', 'Partially Received', 'Fully Received', 'Rejected')),
            notes TEXT,
            is_demo INTEGER NOT NULL DEFAULT 0 CHECK (is_demo IN (0, 1)),
            created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
            CHECK (damaged_qty <= received_qty),
            UNIQUE (goods_received_id, order_item_id)
        )
        """
    )
    con.execute("CREATE INDEX IF NOT EXISTS idx_grn_items_grn ON goods_received_items(goods_received_id)")
    con.execute("CREATE INDEX IF NOT EXISTS idx_grn_items_po_item ON goods_received_items(order_item_id)")

    # Backfill goods_received_items ONLY where an exact order_item_id link already exists.
    for grn in con.execute("SELECT * FROM goods_received").fetchall():
        delivery_date = grn["delivery_date"] or (str(grn["received_at"] or now)[:10])
        if grn["order_item_id"] is not None:
            oi = con.execute("SELECT id, quantity FROM order_items WHERE id = ?", (int(grn["order_item_id"]),)).fetchone()
            if oi:
                exists = con.execute(
                    "SELECT 1 FROM goods_received_items WHERE goods_received_id = ? AND order_item_id = ?",
                    (int(grn["id"]), int(oi["id"])),
                ).fetchone()
                if not exists:
                    rec_q = quantize_qty(grn["received_qty"])
                    ord_q = quantize_qty(oi["quantity"])
                    if grn["condition"] in ("rejected", "damaged"):
                        dam_q = rec_q
                        acc_q = Decimal("0")
                        d_status = "Rejected"
                    else:
                        dam_q = Decimal("0")
                        acc_q = rec_q
                        d_status = "Fully Received" if acc_q >= ord_q else ("Partially Received" if acc_q > 0 else "Not Received")
                    con.execute(
                        """
                        INSERT INTO goods_received_items
                            (goods_received_id, purchase_order_id, order_item_id,
                             received_qty, damaged_qty, accepted_qty, delivery_status, notes, is_demo, created_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            int(grn["id"]), int(grn["purchase_order_id"]), int(oi["id"]),
                            float(rec_q), float(dam_q), float(acc_q), d_status,
                            grn["notes"], int(grn["is_demo"]), grn["created_at"],
                        ),
                    )
                    con.execute(
                        "UPDATE goods_received SET overall_status = ?, delivery_date = ?, updated_at = ? WHERE id = ?",
                        (d_status, delivery_date, now, int(grn["id"])),
                    )
                    stats["grn_items_backfilled"] += 1
        else:
            # Historical GRN without product link: do NOT invent product/qty mapping!
            con.execute(
                "UPDATE goods_received SET is_legacy_incomplete = 1, delivery_date = ?, updated_at = ? WHERE id = ?",
                (delivery_date, now, int(grn["id"])),
            )
            stats["grn_marked_incomplete"] += 1

    # 5. Invoice & invoice_items three-way matching foundation columns
    _add_column_if_missing(con, "invoices", "matching_mode", "TEXT NOT NULL DEFAULT 'legacy_header'")
    _add_column_if_missing(con, "invoices", "three_way_status", "TEXT NOT NULL DEFAULT 'header_only'")
    _add_column_if_missing(con, "invoices", "three_way_report_json", "TEXT NOT NULL DEFAULT '{}'")
    _add_column_if_missing(con, "invoices", "is_legacy_incomplete", "INTEGER NOT NULL DEFAULT 0")

    _add_column_if_missing(con, "invoice_items", "order_item_id", "INTEGER REFERENCES order_items(id) ON DELETE SET NULL")
    _add_column_if_missing(con, "invoice_items", "normalized_item_name", "TEXT")
    _add_column_if_missing(con, "invoice_items", "description", "TEXT")
    _add_column_if_missing(con, "invoice_items", "match_status", "TEXT NOT NULL DEFAULT 'unmatched'")
    _add_column_if_missing(con, "invoice_items", "match_note", "TEXT")
    con.execute("CREATE INDEX IF NOT EXISTS idx_invoice_items_po_item ON invoice_items(order_item_id)")

    # Mark pre-existing header-only invoices (without invoice_items) accurately without inventing items
    cur_inv = con.execute(
        """
        UPDATE invoices
        SET is_legacy_incomplete = 1,
            matching_mode = 'legacy_header',
            three_way_status = 'header_only'
        WHERE NOT EXISTS (SELECT 1 FROM invoice_items ii WHERE ii.invoice_id = invoices.id)
          AND is_legacy_incomplete = 0
        """
    )
    stats["invoices_marked_incomplete"] = cur_inv.rowcount

    log_audit(
        con,
        shop_id,
        actor_user_id=owner_id,
        event_type="migration",
        day_label="System",
        decision="Migrated",
        reason=(
            f"Applied schema v3: {stats['supplier_codes_assigned']} supplier codes, "
            f"{stats['accounts_backfilled']} accounts preserved, "
            f"{stats['grn_items_backfilled']} GRN item rows backfilled, "
            f"{stats['grn_marked_incomplete']} legacy GRNs marked incomplete, "
            f"{stats['invoices_marked_incomplete']} header-only invoices marked."
        ),
        metadata=stats,
        is_demo=0,
        created_at=now,
    )
    return stats


def _apply_migration_v4(con: sqlite3.Connection, owner_id: int, shop_id: int, now: str) -> dict[str, int]:
    """Non-destructive v4 migration: protected invoice documents, controlled corrections, checks & extraction metadata."""
    stats = {"columns_added": 0}

    con.execute(
        """
        CREATE TABLE IF NOT EXISTS invoice_documents (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            shop_id INTEGER NOT NULL REFERENCES shops(id) ON DELETE CASCADE,
            invoice_id INTEGER REFERENCES invoices(id) ON DELETE SET NULL,
            original_filename TEXT NOT NULL,
            stored_filename TEXT NOT NULL UNIQUE,
            mime_type TEXT NOT NULL,
            size_bytes INTEGER NOT NULL CHECK (size_bytes > 0),
            sha256 TEXT NOT NULL,
            page_count INTEGER NOT NULL DEFAULT 1 CHECK (page_count > 0),
            extraction_method TEXT NOT NULL,
            extracted_json TEXT NOT NULL DEFAULT '{}',
            calculated_json TEXT NOT NULL DEFAULT '{}',
            uncertain_fields_json TEXT NOT NULL DEFAULT '[]',
            warnings_json TEXT NOT NULL DEFAULT '[]',
            consent_given INTEGER NOT NULL DEFAULT 0 CHECK (consent_given IN (0, 1)),
            is_demo INTEGER NOT NULL DEFAULT 0 CHECK (is_demo IN (0, 1)),
            created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
        )
        """
    )
    con.execute(
        """
        CREATE TABLE IF NOT EXISTS invoice_corrections (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            shop_id INTEGER NOT NULL REFERENCES shops(id) ON DELETE CASCADE,
            invoice_id INTEGER NOT NULL REFERENCES invoices(id) ON DELETE CASCADE,
            document_id INTEGER REFERENCES invoice_documents(id) ON DELETE SET NULL,
            field_name TEXT NOT NULL,
            original_value TEXT,
            corrected_value TEXT,
            reason TEXT NOT NULL,
            is_sensitive INTEGER NOT NULL DEFAULT 0 CHECK (is_sensitive IN (0, 1)),
            corrected_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
            created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
        )
        """
    )
    con.execute("CREATE INDEX IF NOT EXISTS idx_invoice_documents_shop ON invoice_documents(shop_id, created_at)")
    con.execute("CREATE INDEX IF NOT EXISTS idx_invoice_documents_invoice ON invoice_documents(invoice_id)")
    con.execute("CREATE INDEX IF NOT EXISTS idx_invoice_corrections_invoice ON invoice_corrections(invoice_id, created_at)")

    for col, col_def in (
        ("document_id", "INTEGER REFERENCES invoice_documents(id) ON DELETE SET NULL"),
        ("extraction_method", "TEXT"),
        ("invoice_date", "TEXT"),
        ("currency", "TEXT NOT NULL DEFAULT 'INR'"),
        ("subtotal_paise", "INTEGER"),
        ("tax_paise", "INTEGER"),
        ("discount_paise", "INTEGER"),
        ("extracted_json", "TEXT NOT NULL DEFAULT '{}'"),
        ("calculated_json", "TEXT NOT NULL DEFAULT '{}'"),
        ("uncertain_fields_json", "TEXT NOT NULL DEFAULT '[]'"),
        ("checks_json", "TEXT NOT NULL DEFAULT '[]'"),
        ("final_decision_label", "TEXT"),
        ("has_corrections", "INTEGER NOT NULL DEFAULT 0"),
    ):
        if _add_column_if_missing(con, "invoices", col, col_def):
            stats["columns_added"] += 1

    log_audit(
        con,
        shop_id,
        actor_user_id=owner_id,
        event_type="migration",
        day_label="System",
        decision="Migrated",
        reason=(
            f"Applied schema v4: created invoice_documents and invoice_corrections tables, "
            f"added {stats['columns_added']} extraction/audit column(s) to invoices."
        ),
        metadata=stats,
        is_demo=0,
        created_at=now,
    )
    return stats


def _apply_migration_v5(con: sqlite3.Connection, owner_id: int, shop_id: int, now: str) -> dict[str, int]:
    """Non-destructive v5 migration: Cashfree sandbox beneficiary mapping & transfer tracking on payments.

    Rebuilds `payments` only to widen the status CHECK constraint while preserving all existing rows and IDs.
    Does NOT auto-map any supplier to a Cashfree beneficiary.
    """
    stats = {"payments_preserved": 0, "columns_added": 0}

    if _add_column_if_missing(con, "shops", "payment_provider", "TEXT NOT NULL DEFAULT 'LOCAL_SIMULATION'"):
        stats["columns_added"] += 1

    for col, col_def in (
        ("cashfree_beneficiary_id", "TEXT"),
        ("cashfree_beneficiary_status", "TEXT NOT NULL DEFAULT 'unlinked'"),
        ("cashfree_verified_at", "TEXT"),
        ("cashfree_owner_confirmed_at", "TEXT"),
        ("cashfree_owner_confirmed_by", "INTEGER REFERENCES users(id) ON DELETE SET NULL"),
    ):
        if _add_column_if_missing(con, "supplier_accounts", col, col_def):
            stats["columns_added"] += 1

    con.execute(
        """
        CREATE UNIQUE INDEX IF NOT EXISTS idx_supplier_accounts_cf_bene
        ON supplier_accounts(cashfree_beneficiary_id) WHERE cashfree_beneficiary_id IS NOT NULL
        """
    )

    pay_cols = _table_columns(con, "payments")
    if "transfer_id" not in pay_cols:
        stats["payments_preserved"] = int(con.execute("SELECT COUNT(*) FROM payments").fetchone()[0])
        con.execute("PRAGMA foreign_keys = OFF")
        try:
            con.execute(
                """
                CREATE TABLE payments_v5 (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    shop_id INTEGER NOT NULL REFERENCES shops(id) ON DELETE CASCADE,
                    invoice_id INTEGER NOT NULL REFERENCES invoices(id) ON DELETE RESTRICT,
                    purchase_order_id INTEGER NOT NULL REFERENCES purchase_orders(id) ON DELETE RESTRICT,
                    supplier_id INTEGER NOT NULL REFERENCES suppliers(id) ON DELETE RESTRICT,
                    trusted_account_id INTEGER NOT NULL REFERENCES supplier_accounts(id) ON DELETE RESTRICT,
                    payment_ref TEXT NOT NULL UNIQUE,
                    provider TEXT NOT NULL DEFAULT 'LOCAL_SIMULATION' CHECK (provider IN ('LOCAL_SIMULATION', 'CASHFREE_SANDBOX')),
                    beneficiary_id TEXT,
                    transfer_id TEXT UNIQUE,
                    cf_transfer_id TEXT,
                    amount_paise INTEGER NOT NULL CHECK (amount_paise > 0),
                    currency TEXT NOT NULL DEFAULT 'INR',
                    account_ref_snapshot TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'simulated_paid' CHECK (status IN ('simulated_paid', 'processing', 'succeeded', 'failed', 'reversed')),
                    provider_status TEXT,
                    status_code TEXT,
                    transaction_reference TEXT,
                    failure_reason TEXT,
                    approved_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
                    is_demo INTEGER NOT NULL DEFAULT 0 CHECK (is_demo IN (0, 1)),
                    paid_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
                    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
                    updated_at TEXT
                )
                """
            )
            con.execute(
                """
                INSERT INTO payments_v5 (
                    id, shop_id, invoice_id, purchase_order_id, supplier_id, trusted_account_id,
                    payment_ref, provider, amount_paise, currency, account_ref_snapshot,
                    status, provider_status, approved_by, is_demo, paid_at, created_at, updated_at
                )
                SELECT id, shop_id, invoice_id, purchase_order_id, supplier_id, trusted_account_id,
                       payment_ref, 'LOCAL_SIMULATION', amount_paise, 'INR', account_ref_snapshot,
                       status, status, approved_by, is_demo, paid_at, created_at, paid_at
                FROM payments
                """
            )
            con.execute("DROP TABLE payments")
            con.execute("ALTER TABLE payments_v5 RENAME TO payments")
        finally:
            con.execute("PRAGMA foreign_keys = ON")

        con.execute("CREATE INDEX IF NOT EXISTS idx_payments_shop_paid_at ON payments(shop_id, paid_at)")
        con.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_payments_unique_active_po ON payments(purchase_order_id) WHERE status IN ('simulated_paid', 'processing', 'succeeded')"
        )
        con.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_payments_unique_active_invoice ON payments(invoice_id) WHERE status IN ('simulated_paid', 'processing', 'succeeded')"
        )

    log_audit(
        con,
        shop_id,
        actor_user_id=owner_id,
        event_type="migration",
        day_label="System",
        decision="Migrated",
        reason=(
            f"Applied schema v5: preserved {stats['payments_preserved']} historical payment(s), "
            f"added Cashfree sandbox beneficiary mapping & transfer tracking."
        ),
        metadata=stats,
        is_demo=0,
        created_at=now,
    )
    return stats


def _apply_migration_v6(con: sqlite3.Connection, owner_id: int, shop_id: int, now: str) -> dict[str, int]:
    """Non-destructive v6 migration: RazorpayX Test Mode provider, supplier mapping & payout tracking.

    Preserves all historical payments and existing supplier accounts.
    Does NOT auto-link any supplier to RazorpayX IDs.
    """
    stats = {"payments_preserved": 0, "columns_added": 0}

    # 1. Widen shops.payment_provider CHECK constraint to allow RAZORPAYX_TEST
    shop_sql_row = con.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='shops'").fetchone()
    if shop_sql_row and "RAZORPAYX_TEST" not in (shop_sql_row["sql"] or ""):
        con.execute("PRAGMA foreign_keys = OFF")
        try:
            con.execute(
                """
                CREATE TABLE shops_v6 (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    owner_id INTEGER NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
                    name TEXT NOT NULL,
                    slug TEXT NOT NULL UNIQUE COLLATE NOCASE,
                    currency TEXT NOT NULL DEFAULT 'INR' CHECK (length(currency) = 3),
                    approval_threshold_paise INTEGER NOT NULL DEFAULT 550000 CHECK (approval_threshold_paise >= 0),
                    rent_reserve_paise INTEGER NOT NULL DEFAULT 300000 CHECK (rent_reserve_paise >= 0),
                    payment_provider TEXT NOT NULL DEFAULT 'LOCAL_SIMULATION' CHECK (payment_provider IN ('LOCAL_SIMULATION', 'RAZORPAYX_TEST')),
                    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
                    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
                )
                """
            )
            con.execute(
                """
                INSERT INTO shops_v6 (id, owner_id, name, slug, currency, approval_threshold_paise, rent_reserve_paise, payment_provider, created_at, updated_at)
                SELECT id, owner_id, name, slug, currency, approval_threshold_paise, rent_reserve_paise, payment_provider, created_at, updated_at
                FROM shops
                """
            )
            con.execute("DROP TABLE shops")
            con.execute("ALTER TABLE shops_v6 RENAME TO shops")
        finally:
            con.execute("PRAGMA foreign_keys = ON")

    # 2. Add RazorpayX mapping columns to supplier_accounts
    for col, col_def in (
        ("razorpay_contact_id", "TEXT"),
        ("razorpay_fund_account_id", "TEXT"),
        ("razorpay_mapping_status", "TEXT NOT NULL DEFAULT 'unlinked'"),
        ("razorpay_verification_status", "TEXT NOT NULL DEFAULT 'unverified'"),
        ("razorpay_verified_at", "TEXT"),
        ("razorpay_owner_confirmed_at", "TEXT"),
        ("razorpay_owner_confirmed_by", "INTEGER REFERENCES users(id) ON DELETE SET NULL"),
        ("razorpay_beneficiary_masked", "TEXT"),
    ):
        if _add_column_if_missing(con, "supplier_accounts", col, col_def):
            stats["columns_added"] += 1

    con.execute(
        """
        CREATE UNIQUE INDEX IF NOT EXISTS idx_supplier_accounts_rzp_fa
        ON supplier_accounts(razorpay_fund_account_id) WHERE razorpay_fund_account_id IS NOT NULL
        """
    )

    # 3. Rebuild payments only if RAZORPAYX_TEST columns/constraint are missing
    pay_sql_row = con.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='payments'").fetchone()
    if pay_sql_row and ("RAZORPAYX_TEST" not in (pay_sql_row["sql"] or "") or "razorpay_payout_id" not in _table_columns(con, "payments")):
        stats["payments_preserved"] = int(con.execute("SELECT COUNT(*) FROM payments").fetchone()[0])
        con.execute("PRAGMA foreign_keys = OFF")
        try:
            con.execute(
                """
                CREATE TABLE payments_v6 (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    shop_id INTEGER NOT NULL REFERENCES shops(id) ON DELETE CASCADE,
                    invoice_id INTEGER NOT NULL REFERENCES invoices(id) ON DELETE RESTRICT,
                    purchase_order_id INTEGER NOT NULL REFERENCES purchase_orders(id) ON DELETE RESTRICT,
                    supplier_id INTEGER NOT NULL REFERENCES suppliers(id) ON DELETE RESTRICT,
                    trusted_account_id INTEGER NOT NULL REFERENCES supplier_accounts(id) ON DELETE RESTRICT,
                    payment_ref TEXT NOT NULL UNIQUE,
                    provider TEXT NOT NULL DEFAULT 'LOCAL_SIMULATION' CHECK (provider IN ('LOCAL_SIMULATION', 'CASHFREE_SANDBOX', 'RAZORPAYX_TEST')),
                    beneficiary_id TEXT,
                    transfer_id TEXT UNIQUE,
                    cf_transfer_id TEXT,
                    razorpay_payout_id TEXT UNIQUE,
                    idempotency_key TEXT UNIQUE,
                    reference_id TEXT UNIQUE,
                    payment_mode TEXT,
                    beneficiary_snapshot_json TEXT,
                    amount_paise INTEGER NOT NULL CHECK (amount_paise > 0),
                    currency TEXT NOT NULL DEFAULT 'INR',
                    account_ref_snapshot TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'simulated_paid' CHECK (status IN ('simulated_paid', 'processing', 'succeeded', 'failed', 'reversed')),
                    provider_status TEXT,
                    status_code TEXT,
                    transaction_reference TEXT,
                    failure_reason TEXT,
                    approved_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
                    is_demo INTEGER NOT NULL DEFAULT 0 CHECK (is_demo IN (0, 1)),
                    paid_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
                    reconciled_at TEXT,
                    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
                    updated_at TEXT
                )
                """
            )
            con.execute(
                """
                INSERT INTO payments_v6 (
                    id, shop_id, invoice_id, purchase_order_id, supplier_id, trusted_account_id,
                    payment_ref, provider, beneficiary_id, transfer_id, cf_transfer_id,
                    amount_paise, currency, account_ref_snapshot, status, provider_status,
                    status_code, transaction_reference, failure_reason, approved_by,
                    is_demo, paid_at, created_at, updated_at
                )
                SELECT id, shop_id, invoice_id, purchase_order_id, supplier_id, trusted_account_id,
                       payment_ref, provider, beneficiary_id, transfer_id, cf_transfer_id,
                       amount_paise, currency, account_ref_snapshot, status, provider_status,
                       status_code, transaction_reference, failure_reason, approved_by,
                       is_demo, paid_at, created_at, updated_at
                FROM payments
                """
            )
            con.execute("DROP TABLE payments")
            con.execute("ALTER TABLE payments_v6 RENAME TO payments")
        finally:
            con.execute("PRAGMA foreign_keys = ON")

        con.execute("CREATE INDEX IF NOT EXISTS idx_payments_shop_paid_at ON payments(shop_id, paid_at)")
        con.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_payments_unique_active_po ON payments(purchase_order_id) WHERE status IN ('simulated_paid', 'processing', 'succeeded')"
        )
        con.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_payments_unique_active_invoice ON payments(invoice_id) WHERE status IN ('simulated_paid', 'processing', 'succeeded')"
        )

    log_audit(
        con,
        shop_id,
        actor_user_id=owner_id,
        event_type="migration",
        day_label="System",
        decision="Migrated",
        reason=(
            f"Applied schema v6: preserved {stats['payments_preserved']} historical payment(s), "
            f"added RazorpayX Test Mode provider, supplier mapping & payout tracking."
        ),
        metadata=stats,
        is_demo=0,
        created_at=now,
    )
    return stats


def _apply_migration_v7(con: sqlite3.Connection, owner_id: int, shop_id: int, now: str) -> dict[str, Any]:
    """Non-destructive v7 migration: remove obsolete Cashfree runtime schema when safe.

    Preserves all historical financial records, RazorpayX mappings, selected
    RAZORPAYX_TEST provider, and flags any unresolved historical Cashfree payment
    for manual reconciliation instead of deleting it.

    NOTE: Caller (init_db) must have PRAGMA foreign_keys = OFF before BEGIN IMMEDIATE.
    """
    stats: dict[str, Any] = {
        "payments_preserved": 0,
        "historical_cashfree_payments": 0,
        "unresolved_cashfree_payments": 0,
        "shops_provider_reset": 0,
        "supplier_accounts_rebuilt": False,
        "payments_rebuilt": False,
    }
    stats["payments_preserved"] = int(con.execute("SELECT COUNT(*) FROM payments").fetchone()[0])

    # 1. Check for historical Cashfree payment records before altering anything.
    pay_cols = _table_columns(con, "payments")
    cf_where = "provider = 'CASHFREE_SANDBOX' OR cf_transfer_id IS NOT NULL" if "cf_transfer_id" in pay_cols else "provider = 'CASHFREE_SANDBOX'"
    cf_payments = con.execute(f"SELECT id, status, transfer_id FROM payments WHERE {cf_where}").fetchall()
    stats["historical_cashfree_payments"] = len(cf_payments)
    unresolved_cf = [r for r in cf_payments if str(r["status"]) == "processing"]
    stats["unresolved_cashfree_payments"] = len(unresolved_cf)
    for row in unresolved_cf:
        note = (
            "MANUAL RECONCILIATION REQUIRED: Cashfree adapter removed in schema v7. "
            f"Unresolved transfer {row['transfer_id'] or row['id']} preserved under payment hold."
        )
        con.execute(
            "UPDATE payments SET failure_reason = COALESCE(failure_reason || ' | ', '') || ?, updated_at = ? WHERE id = ?",
            (note, now, int(row["id"])),
        )
        log_audit(
            con,
            shop_id,
            payment_id=int(row["id"]),
            actor_user_id=owner_id,
            event_type="cashfree_manual_reconciliation_required",
            day_label="System",
            decision="Hold Preserved",
            reason=note,
            metadata={"payment_id": int(row["id"]), "transfer_id": row["transfer_id"]},
            is_demo=0,
            created_at=now,
        )

    # 2. Ensure shops.payment_provider only allows LOCAL_SIMULATION or RAZORPAYX_TEST.
    shop_sql = str((con.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='shops'").fetchone() or [""])[0] or "")
    if "CASHFREE_SANDBOX" in shop_sql:
        cf_shops = con.execute("SELECT id FROM shops WHERE payment_provider = 'CASHFREE_SANDBOX'").fetchall()
        for sh in cf_shops:
            con.execute(
                "UPDATE shops SET payment_provider = 'LOCAL_SIMULATION', updated_at = ? WHERE id = ?",
                (now, int(sh["id"])),
            )
            stats["shops_provider_reset"] += 1
        con.execute(
            """
            CREATE TABLE shops_v7 (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                owner_id INTEGER NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
                name TEXT NOT NULL,
                slug TEXT NOT NULL UNIQUE COLLATE NOCASE,
                currency TEXT NOT NULL DEFAULT 'INR' CHECK (length(currency) = 3),
                approval_threshold_paise INTEGER NOT NULL DEFAULT 550000 CHECK (approval_threshold_paise >= 0),
                rent_reserve_paise INTEGER NOT NULL DEFAULT 300000 CHECK (rent_reserve_paise >= 0),
                payment_provider TEXT NOT NULL DEFAULT 'LOCAL_SIMULATION' CHECK (payment_provider IN ('LOCAL_SIMULATION', 'RAZORPAYX_TEST')),
                created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
                updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
            )
            """
        )
        con.execute(
            """
            INSERT INTO shops_v7 (
                id, owner_id, name, slug, currency, approval_threshold_paise,
                rent_reserve_paise, payment_provider, created_at, updated_at
            )
            SELECT id, owner_id, name, slug, currency, approval_threshold_paise,
                   rent_reserve_paise, payment_provider, created_at, updated_at
            FROM shops
            """
        )
        con.execute("DROP TABLE shops")
        con.execute("ALTER TABLE shops_v7 RENAME TO shops")

    # 3. Remove obsolete Cashfree columns from supplier_accounts only if proven completely unused.
    sa_cols = _table_columns(con, "supplier_accounts")
    if "cashfree_beneficiary_id" in sa_cols:
        cf_used = int(
            con.execute(
                "SELECT COUNT(*) FROM supplier_accounts WHERE cashfree_beneficiary_id IS NOT NULL "
                "OR (cashfree_beneficiary_status IS NOT NULL AND cashfree_beneficiary_status != 'unlinked')"
            ).fetchone()[0]
        )
        if cf_used == 0:
            con.execute("DROP INDEX IF EXISTS idx_supplier_accounts_cf_bene")
            con.execute(
                """
                CREATE TABLE supplier_accounts_v7 (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    supplier_id INTEGER NOT NULL REFERENCES suppliers(id) ON DELETE CASCADE,
                    account_ref TEXT NOT NULL,
                    account_label TEXT,
                    bank_name TEXT,
                    ifsc TEXT,
                    upi_id TEXT,
                    verification_status TEXT NOT NULL DEFAULT 'unverified'
                        CHECK (verification_status IN ('unverified', 'pending_verification', 'verified', 'rejected')),
                    independent_check_ref TEXT,
                    independent_check_note TEXT,
                    independent_checked_at TEXT,
                    owner_confirmed_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
                    owner_confirmed_at TEXT,
                    owner_confirmation_note TEXT,
                    is_trusted INTEGER NOT NULL DEFAULT 0 CHECK (is_trusted IN (0, 1)),
                    is_primary INTEGER NOT NULL DEFAULT 1 CHECK (is_primary IN (0, 1)),
                    verified_at TEXT,
                    razorpay_contact_id TEXT,
                    razorpay_fund_account_id TEXT,
                    razorpay_mapping_status TEXT NOT NULL DEFAULT 'unlinked',
                    razorpay_verification_status TEXT NOT NULL DEFAULT 'unverified',
                    razorpay_verified_at TEXT,
                    razorpay_owner_confirmed_at TEXT,
                    razorpay_owner_confirmed_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
                    razorpay_beneficiary_masked TEXT,
                    is_demo INTEGER NOT NULL DEFAULT 0 CHECK (is_demo IN (0, 1)),
                    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
                    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
                    UNIQUE (supplier_id, account_ref)
                )
                """
            )
            con.execute(
                """
                INSERT INTO supplier_accounts_v7 (
                    id, supplier_id, account_ref, account_label, bank_name, ifsc, upi_id,
                    verification_status, independent_check_ref, independent_check_note, independent_checked_at,
                    owner_confirmed_by, owner_confirmed_at, owner_confirmation_note,
                    is_trusted, is_primary, verified_at,
                    razorpay_contact_id, razorpay_fund_account_id, razorpay_mapping_status,
                    razorpay_verification_status, razorpay_verified_at, razorpay_owner_confirmed_at,
                    razorpay_owner_confirmed_by, razorpay_beneficiary_masked,
                    is_demo, created_at, updated_at
                )
                SELECT id, supplier_id, account_ref, account_label, bank_name, ifsc, upi_id,
                       verification_status, independent_check_ref, independent_check_note, independent_checked_at,
                       owner_confirmed_by, owner_confirmed_at, owner_confirmation_note,
                       is_trusted, is_primary, verified_at,
                       razorpay_contact_id, razorpay_fund_account_id, razorpay_mapping_status,
                       razorpay_verification_status, razorpay_verified_at, razorpay_owner_confirmed_at,
                       razorpay_owner_confirmed_by, razorpay_beneficiary_masked,
                       is_demo, created_at, updated_at
                FROM supplier_accounts
                """
            )
            con.execute("DROP TABLE supplier_accounts")
            con.execute("ALTER TABLE supplier_accounts_v7 RENAME TO supplier_accounts")
            con.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_supplier_accounts_rzp_fa "
                "ON supplier_accounts(razorpay_fund_account_id) WHERE razorpay_fund_account_id IS NOT NULL"
            )
            stats["supplier_accounts_rebuilt"] = True

    # 4. Rebuild payments without Cashfree column/CHECK only when zero historical Cashfree rows exist.
    pay_sql = str((con.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='payments'").fetchone() or [""])[0] or "")
    if stats["historical_cashfree_payments"] == 0 and ("cf_transfer_id" in pay_cols or "CASHFREE_SANDBOX" in pay_sql):
        con.execute(
            """
            CREATE TABLE payments_v7 (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                shop_id INTEGER NOT NULL REFERENCES shops(id) ON DELETE CASCADE,
                invoice_id INTEGER NOT NULL REFERENCES invoices(id) ON DELETE RESTRICT,
                purchase_order_id INTEGER NOT NULL REFERENCES purchase_orders(id) ON DELETE RESTRICT,
                supplier_id INTEGER NOT NULL REFERENCES suppliers(id) ON DELETE RESTRICT,
                trusted_account_id INTEGER NOT NULL REFERENCES supplier_accounts(id) ON DELETE RESTRICT,
                payment_ref TEXT NOT NULL UNIQUE,
                provider TEXT NOT NULL DEFAULT 'LOCAL_SIMULATION' CHECK (provider IN ('LOCAL_SIMULATION', 'RAZORPAYX_TEST')),
                beneficiary_id TEXT,
                transfer_id TEXT UNIQUE,
                razorpay_payout_id TEXT UNIQUE,
                idempotency_key TEXT UNIQUE,
                reference_id TEXT UNIQUE,
                payment_mode TEXT,
                beneficiary_snapshot_json TEXT,
                amount_paise INTEGER NOT NULL CHECK (amount_paise > 0),
                currency TEXT NOT NULL DEFAULT 'INR',
                account_ref_snapshot TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'simulated_paid' CHECK (status IN ('simulated_paid', 'processing', 'succeeded', 'failed', 'reversed')),
                provider_status TEXT,
                status_code TEXT,
                transaction_reference TEXT,
                failure_reason TEXT,
                approved_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
                is_demo INTEGER NOT NULL DEFAULT 0 CHECK (is_demo IN (0, 1)),
                paid_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
                reconciled_at TEXT,
                created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
                updated_at TEXT
            )
            """
        )
        con.execute(
            """
            INSERT INTO payments_v7 (
                id, shop_id, invoice_id, purchase_order_id, supplier_id, trusted_account_id,
                payment_ref, provider, beneficiary_id, transfer_id, razorpay_payout_id,
                idempotency_key, reference_id, payment_mode, beneficiary_snapshot_json,
                amount_paise, currency, account_ref_snapshot, status, provider_status,
                status_code, transaction_reference, failure_reason, approved_by,
                is_demo, paid_at, reconciled_at, created_at, updated_at
            )
            SELECT id, shop_id, invoice_id, purchase_order_id, supplier_id, trusted_account_id,
                   payment_ref, provider, beneficiary_id, transfer_id, razorpay_payout_id,
                   idempotency_key, reference_id, payment_mode, beneficiary_snapshot_json,
                   amount_paise, currency, account_ref_snapshot, status, provider_status,
                   status_code, transaction_reference, failure_reason, approved_by,
                   is_demo, paid_at, reconciled_at, created_at, updated_at
            FROM payments
            """
        )
        con.execute("DROP TABLE payments")
        con.execute("ALTER TABLE payments_v7 RENAME TO payments")
        con.execute("CREATE INDEX IF NOT EXISTS idx_payments_shop_paid_at ON payments(shop_id, paid_at)")
        con.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_payments_unique_active_po "
            "ON payments(purchase_order_id) WHERE status IN ('simulated_paid', 'processing', 'succeeded')"
        )
        con.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_payments_unique_active_invoice "
            "ON payments(invoice_id) WHERE status IN ('simulated_paid', 'processing', 'succeeded')"
        )
        stats["payments_rebuilt"] = True

    log_audit(
        con,
        shop_id,
        actor_user_id=owner_id,
        event_type="migration",
        day_label="System",
        decision="Migrated",
        reason=(
            f"Applied schema v7: consolidated payment providers to LOCAL_SIMULATION and RAZORPAYX_TEST; "
            f"preserved {stats['payments_preserved']} historical payment(s)."
        ),
        metadata=stats,
        is_demo=0,
        created_at=now,
    )
    return stats


def _apply_migration_v8(con: sqlite3.Connection, owner_id: int, shop_id: int, now: str) -> dict[str, Any]:
    """Non-destructive v8 migration: isolated evaluation runs, manual baseline sessions & annotations."""
    con.execute(
        """
        CREATE TABLE IF NOT EXISTS evaluation_runs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            shop_id INTEGER NOT NULL REFERENCES shops(id) ON DELETE CASCADE,
            dataset_id TEXT NOT NULL,
            dataset_version TEXT NOT NULL,
            budget_limit_paise INTEGER NOT NULL,
            approval_threshold_paise INTEGER NOT NULL,
            reserve_target_paise INTEGER NOT NULL,
            provider_used TEXT NOT NULL,
            metrics_json TEXT NOT NULL,
            scenarios_json TEXT NOT NULL,
            started_at TEXT NOT NULL,
            completed_at TEXT NOT NULL,
            created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
        )
        """
    )
    con.execute(
        """
        CREATE TABLE IF NOT EXISTS evaluation_manual_sessions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            shop_id INTEGER NOT NULL REFERENCES shops(id) ON DELETE CASCADE,
            dataset_id TEXT NOT NULL,
            dataset_version TEXT NOT NULL,
            reviewer_name TEXT NOT NULL DEFAULT 'Human Reviewer',
            answers_json TEXT NOT NULL,
            metrics_json TEXT NOT NULL,
            scenarios_json TEXT NOT NULL,
            started_at TEXT NOT NULL,
            completed_at TEXT NOT NULL,
            duration_seconds INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
        )
        """
    )
    con.execute(
        """
        CREATE TABLE IF NOT EXISTS invoice_annotations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            shop_id INTEGER NOT NULL REFERENCES shops(id) ON DELETE CASCADE,
            invoice_id INTEGER NOT NULL UNIQUE REFERENCES invoices(id) ON DELETE CASCADE,
            expected_decision TEXT NOT NULL CHECK (expected_decision IN ('Pay', 'Block', 'Hold', 'Approve')),
            notes TEXT,
            annotated_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
            created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
            updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
        )
        """
    )
    log_audit(
        con,
        shop_id,
        actor_user_id=owner_id,
        event_type="migration",
        day_label="System",
        decision="Migrated",
        reason="Applied schema v8: added evaluation_runs, evaluation_manual_sessions, and invoice_annotations tables.",
        is_demo=0,
        created_at=now,
    )
    return {"tables_added": 3}


def _apply_migration_v9(con: sqlite3.Connection, owner_id: int, shop_id: int, now: str) -> dict[str, Any]:
    """Non-destructive v9 migration: Predictive Cash-Flow Protection mode & approval metadata."""
    added = 0
    for table, col, ddl in (
        ("shops", "reserve_protection_mode", "TEXT NOT NULL DEFAULT 'ADVISORY' CHECK (reserve_protection_mode IN ('ADVISORY', 'PROTECTED'))"),
        ("budgets", "reserve_protection_mode", "TEXT NOT NULL DEFAULT 'ADVISORY' CHECK (reserve_protection_mode IN ('ADVISORY', 'PROTECTED'))"),
        ("approvals", "approval_reason", "TEXT DEFAULT 'above_threshold'"),
        ("approvals", "reserve_shortage_paise", "INTEGER NOT NULL DEFAULT 0"),
        ("approvals", "reserve_override_acknowledged", "INTEGER NOT NULL DEFAULT 0 CHECK (reserve_override_acknowledged IN (0, 1))"),
    ):
        if _add_column_if_missing(con, table, col, ddl):
            added += 1
    log_audit(
        con,
        shop_id,
        actor_user_id=owner_id,
        event_type="migration",
        day_label="System",
        decision="Migrated",
        reason=f"Applied schema v9: added Predictive Cash-Flow Protection columns ({added} added, default ADVISORY mode).",
        is_demo=0,
        created_at=now,
    )
    return {"columns_added": added}


def init_db(
    db_path: Path | str = DEFAULT_DB_PATH,
    backup_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Initialize schema, run pending migrations with automatic backup, and seed demo defaults."""
    if _is_postgres_target(db_path):
        url = str(db_path) if isinstance(db_path, str) and db_path.startswith(("postgresql://", "postgres://")) else get_database_url()
        assert url is not None
        return postgres_db.init_postgres_db(url)
    path = Path(db_path)
    backup_path: Path | None = None

    if path.exists() and path.stat().st_size > 0:
        check_con = sqlite3.connect(str(path), timeout=8)
        check_con.row_factory = sqlite3.Row
        try:
            applied = _applied_migrations(check_con)
            has_legacy = _table_exists(check_con, "shop")
            if SCHEMA_VERSION in applied:
                shop_row = check_con.execute("SELECT id, owner_id FROM shops ORDER BY id LIMIT 1").fetchone()
                if shop_row:
                    return {
                        "db_path": str(path),
                        "schema_version": SCHEMA_VERSION,
                        "backup_path": None,
                        "migration_stats": {},
                        "owner_id": int(shop_row["owner_id"]),
                        "shop_id": int(shop_row["id"]),
                    }
        finally:
            check_con.close()
        if SCHEMA_VERSION not in applied and (has_legacy or applied or path.stat().st_size > 0):
            backup_path = backup_database(path, backup_dir=backup_dir, reason=f"pre-v{SCHEMA_VERSION}")

    migration_stats: dict[str, Any] = {}
    now = utc_now()

    # Apply table-rebuilding migrations safely with foreign_keys=OFF OUTSIDE BEGIN IMMEDIATE
    # (SQLite ignores PRAGMA foreign_keys=OFF when inside an active transaction).
    con = connect(path)
    try:
        con.execute("PRAGMA foreign_keys = OFF")
        con.execute("BEGIN IMMEDIATE")
        applied = _applied_migrations(con)

        # Existing v2/v3/v4/v5/v6/v7/v8 databases: run non-destructive migrations in order.
        if _table_exists(con, "suppliers") and any(v not in applied for v in (3, 4, 5, 6, 7, 8, 9)):
            owner_id, shop_id = get_default_context(con)
            if 3 not in applied:
                migration_stats["v3"] = _apply_migration_v3(con, owner_id, shop_id, now)
                con.execute(
                    "INSERT INTO schema_migrations (version, name, applied_at) VALUES (3, ?, ?)",
                    ("supplier_verification_grn_items_three_way_foundation", now),
                )
            if 4 not in applied:
                migration_stats["v4"] = _apply_migration_v4(con, owner_id, shop_id, now)
                con.execute(
                    "INSERT INTO schema_migrations (version, name, applied_at) VALUES (4, ?, ?)",
                    ("invoice_documents_corrections_gemini_foundation", now),
                )
            if 5 not in applied:
                migration_stats["v5"] = _apply_migration_v5(con, owner_id, shop_id, now)
                con.execute(
                    "INSERT INTO schema_migrations (version, name, applied_at) VALUES (5, ?, ?)",
                    ("cashfree_sandbox_payouts_and_beneficiary_mapping", now),
                )
            if 6 not in applied:
                migration_stats["v6"] = _apply_migration_v6(con, owner_id, shop_id, now)
                con.execute(
                    "INSERT INTO schema_migrations (version, name, applied_at) VALUES (6, ?, ?)",
                    ("razorpayx_test_mode_payouts_and_mapping", now),
                )
            if 7 not in applied:
                migration_stats["v7"] = _apply_migration_v7(con, owner_id, shop_id, now)
                con.execute(
                    "INSERT INTO schema_migrations (version, name, applied_at) VALUES (7, ?, ?)",
                    ("consolidate_razorpayx_remove_cashfree", now),
                )
            if 8 not in applied:
                migration_stats["v8"] = _apply_migration_v8(con, owner_id, shop_id, now)
                con.execute(
                    "INSERT INTO schema_migrations (version, name, applied_at) VALUES (8, ?, ?)",
                    ("rp1_evaluation_dashboard_tables", now),
                )
            if 9 not in applied:
                migration_stats["v9"] = _apply_migration_v9(con, owner_id, shop_id, now)
                con.execute(
                    "INSERT INTO schema_migrations (version, name, applied_at) VALUES (9, ?, ?)",
                    ("predictive_cashflow_protection", now),
                )
            _execute_sql_script(con, SCHEMA_SQL)
            con.execute("COMMIT")
            con.execute("PRAGMA foreign_keys = ON")
            return {
                "db_path": str(path),
                "schema_version": SCHEMA_VERSION,
                "backup_path": str(backup_path) if backup_path else None,
                "migration_stats": migration_stats,
                "owner_id": owner_id,
                "shop_id": shop_id,
            }

        # Fresh DB or legacy blob DB
        _execute_sql_script(con, SCHEMA_SQL)
        applied = _applied_migrations(con)

        if 1 not in applied:
            con.execute(
                "INSERT INTO schema_migrations (version, name, applied_at) VALUES (1, ?, ?)",
                ("create_relational_schema", now),
            )
            applied.add(1)

        if 2 not in applied:
            owner_id, shop_id = _seed_demo_foundation(con, now)
            migration_stats["v2"] = _migrate_legacy_shop_table(con, owner_id, shop_id, now)
            con.execute(
                "INSERT INTO schema_migrations (version, name, applied_at) VALUES (2, ?, ?)",
                ("seed_and_migrate_legacy_shop", now),
            )
            applied.add(2)
        else:
            owner_id, shop_id = get_default_context(con)

        if 3 not in applied:
            migration_stats["v3"] = _apply_migration_v3(con, owner_id, shop_id, now)
            con.execute(
                "INSERT INTO schema_migrations (version, name, applied_at) VALUES (3, ?, ?)",
                ("supplier_verification_grn_items_three_way_foundation", now),
            )
            applied.add(3)

        if 4 not in applied:
            migration_stats["v4"] = _apply_migration_v4(con, owner_id, shop_id, now)
            con.execute(
                "INSERT INTO schema_migrations (version, name, applied_at) VALUES (4, ?, ?)",
                ("invoice_documents_corrections_gemini_foundation", now),
            )
            applied.add(4)

        if 5 not in applied:
            con.execute(
                "INSERT INTO schema_migrations (version, name, applied_at) VALUES (5, ?, ?)",
                ("cashfree_sandbox_payouts_and_beneficiary_mapping", now),
            )
            applied.add(5)

        if 6 not in applied:
            con.execute(
                "INSERT INTO schema_migrations (version, name, applied_at) VALUES (6, ?, ?)",
                ("razorpayx_test_mode_payouts_and_mapping", now),
            )
            applied.add(6)

        if 7 not in applied:
            migration_stats["v7"] = _apply_migration_v7(con, owner_id, shop_id, now)
            con.execute(
                "INSERT INTO schema_migrations (version, name, applied_at) VALUES (7, ?, ?)",
                ("consolidate_razorpayx_remove_cashfree", now),
            )
            applied.add(7)

        if 8 not in applied:
            migration_stats["v8"] = _apply_migration_v8(con, owner_id, shop_id, now)
            con.execute(
                "INSERT INTO schema_migrations (version, name, applied_at) VALUES (8, ?, ?)",
                ("rp1_evaluation_dashboard_tables", now),
            )
            applied.add(8)

        if 9 not in applied:
            migration_stats["v9"] = _apply_migration_v9(con, owner_id, shop_id, now)
            con.execute(
                "INSERT INTO schema_migrations (version, name, applied_at) VALUES (9, ?, ?)",
                ("predictive_cashflow_protection", now),
            )
        con.execute("COMMIT")
        con.execute("PRAGMA foreign_keys = ON")
    except Exception:
        if con.in_transaction:
            con.execute("ROLLBACK")
        raise
    finally:
        con.close()

    return {
        "db_path": str(path),
        "schema_version": SCHEMA_VERSION,
        "backup_path": str(backup_path) if backup_path else None,
        "migration_stats": migration_stats,
        "owner_id": owner_id,
        "shop_id": shop_id,
    }


def get_default_context(con: sqlite3.Connection) -> tuple[int, int]:
    """Return (owner_id, shop_id) for the default local shop."""
    shop = con.execute("SELECT id, owner_id FROM shops ORDER BY id LIMIT 1").fetchone()
    if not shop:
        raise RuntimeError("Database is not initialized. Call init_db() first.")
    return int(shop["owner_id"]), int(shop["id"])


def log_audit(
    con: sqlite3.Connection,
    shop_id: int,
    *,
    event_type: str,
    decision: str,
    reason: str,
    invoice_id: int | None = None,
    purchase_order_id: int | None = None,
    payment_id: int | None = None,
    actor_user_id: int | None = None,
    day_label: str = "",
    invoice_number: str = "",
    amount_paise: int = 0,
    metadata: dict[str, Any] | None = None,
    is_demo: int = 0,
    created_at: str | None = None,
) -> int:
    cur = con.execute(
        """
        INSERT INTO audit_logs (
            shop_id, invoice_id, purchase_order_id, payment_id, actor_user_id,
            event_type, day_label, invoice_number, amount_paise, decision, reason,
            metadata_json, is_demo, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            shop_id, invoice_id, purchase_order_id, payment_id, actor_user_id,
            event_type, day_label, invoice_number, max(0, int(amount_paise)),
            decision, reason, json.dumps(metadata or {}), 1 if is_demo else 0,
            created_at or utc_now(),
        ),
    )
    return int(cur.lastrowid)


def get_active_budget(con: sqlite3.Connection, shop_id: int) -> sqlite3.Row:
    row = con.execute(
        """
        SELECT * FROM budgets
        WHERE shop_id = ? AND period_type = 'weekly' AND is_active = 1
        LIMIT 1
        """,
        (shop_id,),
    ).fetchone()
    if not row:
        raise RuntimeError("No active weekly budget configured.")
    return row


def compute_budget_summary(con: sqlite3.Connection, shop_id: int) -> dict[str, int]:
    """Return all budget figures in integer paise using live database records."""
    budget = get_active_budget(con, shop_id)
    limit_paise = int(budget["limit_paise"])
    approval_threshold_paise = int(budget["approval_threshold_paise"])
    reserve_target_paise = int(budget["reserve_target_paise"])

    paid_paise = int(
        con.execute(
            "SELECT COALESCE(SUM(amount_paise), 0) AS total FROM payments WHERE shop_id = ? AND status IN ('simulated_paid', 'succeeded')",
            (shop_id,),
        ).fetchone()["total"]
    )
    processing_paise = int(
        con.execute(
            "SELECT COALESCE(SUM(amount_paise), 0) AS total FROM payments WHERE shop_id = ? AND status = 'processing'",
            (shop_id,),
        ).fetchone()["total"]
    )
    approval_reserved_paise = int(
        con.execute(
            """
            SELECT COALESCE(SUM(a.requested_amount_paise), 0) AS total
            FROM approvals a
            JOIN invoices i ON i.id = a.invoice_id
            WHERE a.shop_id = ? AND a.status = 'pending' AND i.status = 'Review' AND i.action = 'approve'
            """,
            (shop_id,),
        ).fetchone()["total"]
    )
    reserved_paise = approval_reserved_paise + processing_paise
    available_paise = limit_paise - paid_paise - reserved_paise
    safe_to_spend_paise = max(0, available_paise - reserve_target_paise)
    current_shortage_paise = max(0, reserve_target_paise - available_paise)
    bkeys = budget.keys()
    mode = str(budget["reserve_protection_mode"]) if "reserve_protection_mode" in bkeys and budget["reserve_protection_mode"] in ("ADVISORY", "PROTECTED") else "ADVISORY"
    return {
        "budget_id": int(budget["id"]),
        "limit_paise": limit_paise,
        "paid_paise": paid_paise,
        "processing_paise": processing_paise,
        "reserved_paise": reserved_paise,
        "available_paise": available_paise,
        "approval_threshold_paise": approval_threshold_paise,
        "reserve_target_paise": reserve_target_paise,
        "safe_to_spend_paise": safe_to_spend_paise,
        "current_reserve_shortage_paise": current_shortage_paise,
        "reserve_protection_mode": mode,
    }


def _fmt_inr_paise_simple(paise: int) -> str:
    r = paise_to_rupees(int(paise))
    return f"₹{r:,}" if isinstance(r, int) else f"₹{r:,.2f}"


def compute_cashflow_projection(
    budget: dict[str, Any],
    invoice_amount_paise: int,
    *,
    exclude_reserved_paise: int = 0,
) -> dict[str, Any]:
    """Deterministic integer-paise predictive cash-flow projection (zero Gemini math)."""
    amt = int(invoice_amount_paise)
    limit_paise = int(budget["limit_paise"])
    paid_paise = int(budget["paid_paise"])
    reserved_paise = max(0, int(budget["reserved_paise"]) - int(exclude_reserved_paise))
    available_paise = limit_paise - paid_paise - reserved_paise
    threshold_paise = int(budget["approval_threshold_paise"])
    reserve_target_paise = int(budget["reserve_target_paise"])
    mode = str(budget.get("reserve_protection_mode") or "ADVISORY")
    if mode not in ("ADVISORY", "PROTECTED"):
        mode = "ADVISORY"

    projected_available_paise = available_paise - amt
    projected_shortage_paise = max(0, reserve_target_paise - projected_available_paise)
    safe_to_spend_paise = max(0, available_paise - reserve_target_paise)
    exceeds_budget = amt > available_paise
    exceeds_threshold = amt > threshold_paise
    breaches_reserve = projected_shortage_paise > 0 and not exceeds_budget

    if exceeds_budget:
        approval_reason = "budget_exceeded"
        requires_approval = False
    elif exceeds_threshold and breaches_reserve and mode == "PROTECTED":
        approval_reason = "both"
        requires_approval = True
    elif breaches_reserve and mode == "PROTECTED":
        approval_reason = "reserve_protection"
        requires_approval = True
    elif exceeds_threshold:
        approval_reason = "above_threshold"
        requires_approval = True
    else:
        approval_reason = "none"
        requires_approval = False

    a_s = _fmt_inr_paise_simple(amt)
    av_s = _fmt_inr_paise_simple(max(0, available_paise))
    pr_s = _fmt_inr_paise_simple(max(0, projected_available_paise))
    rt_s = _fmt_inr_paise_simple(reserve_target_paise)
    sh_s = _fmt_inr_paise_simple(projected_shortage_paise)

    if exceeds_budget:
        msgs = {
            "en": f"Paying this {a_s} invoice exceeds your available weekly budget balance of {av_s}. Payment will be blocked.",
            "hi": f"इस {a_s} के बिल का भुगतान आपके उपलब्ध साप्ताहिक बजट {av_s} से अधिक है। भुगतान अवरुद्ध किया जाएगा।",
            "mr": f"या {a_s} च्या बिलाचे पेमेंट तुमच्या उपलब्ध साप्ताहिक बजेट {av_s} पेक्षा जास्त आहे. पेमेंट थांबवले जाईल.",
        }
    elif projected_shortage_paise > 0:
        msgs = {
            "en": f"Paying this {a_s} invoice will leave {pr_s} available. This is {sh_s} below your rent reserve target of {rt_s}.",
            "hi": f"इस {a_s} के बिल का भुगतान करने पर {pr_s} शेष रहेंगे। यह आपके किराया आरक्षित लक्ष्य {rt_s} से {sh_s} कम है।",
            "mr": f"या {a_s} च्या बिलाचे पेमेंट केल्यास {pr_s} शिल्लक राहतील. हे तुमच्या भाडे राखीव उद्दिष्ट {rt_s} पेक्षा {sh_s} कमी आहे.",
        }
    else:
        msgs = {
            "en": f"Paying this {a_s} invoice leaves {pr_s} projected weekly budget balance, meeting your rent reserve target of {rt_s}.",
            "hi": f"इस {a_s} के बिल का भुगतान करने के बाद {pr_s} शेष रहेंगे, जो आपके आरक्षित लक्ष्य {rt_s} को पूरा करता है।",
            "mr": f"या {a_s} च्या बिलाचे पेमेंट केल्यानंतर {pr_s} शिल्लक राहतील, जे तुमच्या राखीव उद्दिष्ट {rt_s} ची पूर्तता करते.",
        }

    return {
        "available_paise": available_paise,
        "invoice_amount_paise": amt,
        "existing_reserved_paise": reserved_paise,
        "projected_available_paise": projected_available_paise,
        "reserve_target_paise": reserve_target_paise,
        "projected_shortage_paise": projected_shortage_paise,
        "safe_to_spend_paise": safe_to_spend_paise,
        "approval_threshold_paise": threshold_paise,
        "reserve_protection_mode": mode,
        "exceeds_budget": exceeds_budget,
        "exceeds_threshold": exceeds_threshold,
        "breaches_reserve": breaches_reserve,
        "requires_approval": requires_approval,
        "approval_reason": approval_reason,
        "messages": msgs,
    }


def next_payment_ref(con: sqlite3.Connection, shop_id: int) -> str:
    rows = con.execute("SELECT payment_ref FROM payments WHERE shop_id = ?", (shop_id,)).fetchall()
    max_num = 0
    for r in rows:
        ref = str(r["payment_ref"])
        if ref.startswith("SIM-") and ref[4:].isdigit():
            max_num = max(max_num, int(ref[4:]))
    return f"SIM-{max_num + 1:04d}"


def next_po_number(con: sqlite3.Connection, shop_id: int) -> str:
    rows = con.execute("SELECT po_number FROM purchase_orders WHERE shop_id = ?", (shop_id,)).fetchall()
    max_num = 100
    for r in rows:
        num = str(r["po_number"]).upper()
        if num.startswith("PO-") and num[3:].isdigit():
            max_num = max(max_num, int(num[3:]))
    return f"PO-{max_num + 1}"


def next_grn_number(con: sqlite3.Connection, shop_id: int) -> str:
    rows = con.execute("SELECT grn_number FROM goods_received WHERE shop_id = ?", (shop_id,)).fetchall()
    max_num = 100
    for r in rows:
        num = str(r["grn_number"]).upper().replace(" ", "-")
        if num.startswith("GRN-") and num[4:].isdigit():
            max_num = max(max_num, int(num[4:]))
    return f"GRN-{max_num + 1}"


def next_supplier_code(con: sqlite3.Connection) -> str:
    row = con.execute("SELECT COALESCE(MAX(id), 0) AS max_id FROM suppliers").fetchone()
    return format_supplier_code(int(row["max_id"]) + 1)
