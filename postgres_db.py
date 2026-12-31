"""PostgreSQL adapter and schema v9 migrations for VyapaarRakshak using psycopg 3.

Activated strictly when `DATABASE_URL` is set in the environment.
Never falls back silently to SQLite if a PostgreSQL connection fails.
Never prints or logs `DATABASE_URL` or embedded credentials.
"""
from __future__ import annotations

import os
import re
import uuid
from contextlib import contextmanager
from typing import Any, Iterator
from urllib.parse import parse_qs, urlencode, urlparse, urlunparse

try:
    import psycopg
    from psycopg import IntegrityError as PgIntegrityError
    from psycopg.rows import tuple_row
except ImportError:  # pragma: no cover
    psycopg = None  # type: ignore[assignment]
    PgIntegrityError = Exception  # type: ignore[misc, assignment]
    tuple_row = None  # type: ignore[assignment]

SCHEMA_VERSION = 9

# Tables that have an `id` identity primary key (safe for automatic `RETURNING id`).
_IDENTITY_TABLES = {
    "users",
    "shops",
    "suppliers",
    "supplier_accounts",
    "purchase_orders",
    "order_items",
    "goods_received",
    "goods_received_items",
    "invoices",
    "invoice_items",
    "payments",
    "budgets",
    "approvals",
    "audit_logs",
    "invoice_documents",
    "invoice_corrections",
    "evaluation_runs",
    "evaluation_manual_sessions",
    "invoice_annotations",
}


def normalize_postgres_url(url: str) -> str:
    """Normalize Render postgres:// URLs and enforce sslmode=require for remote hosts."""
    raw = (url or "").strip()
    if raw.startswith("postgres://"):
        raw = "postgresql://" + raw[len("postgres://") :]
    parsed = urlparse(raw)
    if parsed.scheme not in ("postgresql", "postgres"):
        raise ValueError("DATABASE_URL must use postgresql:// or postgres:// scheme.")
    qs = parse_qs(parsed.query, keep_blank_values=True)
    host = (parsed.hostname or "").lower()
    if host not in ("localhost", "127.0.0.1", "::1") and "sslmode" not in qs:
        qs["sslmode"] = ["require"]
    new_query = urlencode(qs, doseq=True)
    return urlunparse(parsed._replace(query=new_query))


class PgRow:
    """Dict- and index-accessible row wrapper compatible with sqlite3.Row."""

    __slots__ = ("_cols", "_vals", "_map")

    def __init__(self, cols: list[str], vals: tuple[Any, ...]):
        self._cols = cols
        self._vals = vals
        self._map = dict(zip(cols, vals))

    def __getitem__(self, key: str | int) -> Any:
        if isinstance(key, int):
            return self._vals[key]
        return self._map[key]

    def get(self, key: str, default: Any = None) -> Any:
        return self._map.get(key, default)

    def keys(self) -> list[str]:
        return list(self._cols)

    def __iter__(self) -> Iterator[Any]:
        return iter(self._vals)

    def __len__(self) -> int:
        return len(self._vals)

    def __repr__(self) -> str:
        return f"PgRow({self._map!r})"


def _qmark_to_percent(sql: str) -> str:
    """Replace `?` parameter placeholders with `%s` outside single-quoted literals."""
    out: list[str] = []
    in_sq = False
    i = 0
    n = len(sql)
    while i < n:
        ch = sql[i]
        if ch == "'":
            out.append(ch)
            if in_sq and i + 1 < n and sql[i + 1] == "'":
                out.append("'")
                i += 2
                continue
            in_sq = not in_sq
        elif ch == "%" and not in_sq:
            out.append("%%")
        elif ch == "?" and not in_sq:
            out.append("%s")
        else:
            out.append(ch)
        i += 1
    return "".join(out)


def _translate_sql(sql: str) -> tuple[str, bool]:
    """Translate SQLite-flavored SQL to PostgreSQL. Returns (sql, expects_returning_id)."""
    s = sql.strip()
    if s.upper().startswith("PRAGMA "):
        return "", False

    is_insert_or_ignore = False
    if re.match(r"(?is)^INSERT\s+OR\s+IGNORE\s+INTO\s+", s):
        s = re.sub(r"(?is)^INSERT\s+OR\s+IGNORE\s+INTO\s+", "INSERT INTO ", s, count=1)
        is_insert_or_ignore = True

    s = _qmark_to_percent(s)

    if is_insert_or_ignore and "ON CONFLICT" not in s.upper():
        s = s.rstrip(";") + " ON CONFLICT DO NOTHING"

    expects_id = False
    m = re.match(r"(?is)^INSERT\s+INTO\s+([a-zA-Z_][a-zA-Z0-9_]*)\b", s)
    if m and "RETURNING" not in s.upper():
        tbl = m.group(1).lower()
        if tbl in _IDENTITY_TABLES:
            s = s.rstrip(";") + " RETURNING id"
            expects_id = True

    return s, expects_id


class PgCursor:
    """sqlite3.Cursor-compatible wrapper over a psycopg 3 cursor."""

    def __init__(self, raw_cur: Any, lastrowid: int | None = None):
        self._cur = raw_cur
        self.lastrowid = lastrowid
        self._cols: list[str] = (
            [d.name for d in raw_cur.description] if getattr(raw_cur, "description", None) else []
        )

    @property
    def rowcount(self) -> int:
        return int(getattr(self._cur, "rowcount", 0) or 0)

    def fetchone(self) -> PgRow | None:
        if not self._cols:
            return None
        row = self._cur.fetchone()
        if row is None:
            return None
        return PgRow(self._cols, tuple(row))

    def fetchall(self) -> list[PgRow]:
        if not self._cols:
            return []
        return [PgRow(self._cols, tuple(r)) for r in self._cur.fetchall()]


class PgConnection:
    """sqlite3.Connection-compatible wrapper over a psycopg 3 connection."""

    is_postgres = True

    def __init__(self, raw_con: Any):
        self._con = raw_con

    def execute(self, sql: str, params: tuple[Any, ...] | list[Any] | None = None) -> PgCursor:
        pg_sql, expects_id = _translate_sql(sql)
        if not pg_sql:
            return PgCursor(type("_Noop", (), {"description": None, "rowcount": 0})())
        cur = self._con.cursor(row_factory=tuple_row)
        cur.execute(pg_sql, tuple(params) if params is not None else None)
        lastrowid: int | None = None
        if expects_id:
            r = cur.fetchone()
            if r is not None and len(r) > 0:
                lastrowid = int(r[0])
            # Re-wrap with empty description so callers don't re-read RETURNING id
            cur_wrap = PgCursor(type("_Done", (), {"description": None, "rowcount": cur.rowcount})(), lastrowid=lastrowid)
            return cur_wrap
        return PgCursor(cur)

    def executescript(self, script: str) -> None:
        cur = self._con.cursor()
        cur.execute(script)

    def commit(self) -> None:
        self._con.commit()

    def rollback(self) -> None:
        self._con.rollback()

    def close(self) -> None:
        self._con.close()


def connect_postgres(database_url: str, *, autocommit: bool = False) -> PgConnection:
    if psycopg is None:
        raise RuntimeError("psycopg 3 is not installed. Run: pip install 'psycopg[binary]>=3.2,<4'")
    norm_url = normalize_postgres_url(database_url)
    raw = psycopg.connect(norm_url, autocommit=autocommit, connect_timeout=15)
    return PgConnection(raw)


@contextmanager
def pg_connection(database_url: str) -> Iterator[PgConnection]:
    con = connect_postgres(database_url, autocommit=False)
    try:
        yield con
        con.rollback()
    finally:
        con.close()


@contextmanager
def pg_transaction(database_url: str) -> Iterator[PgConnection]:
    con = connect_postgres(database_url, autocommit=False)
    try:
        yield con
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


PG_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS schema_migrations (
    version INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    applied_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS users (
    id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
    username TEXT NOT NULL UNIQUE,
    full_name TEXT NOT NULL,
    email TEXT UNIQUE,
    role TEXT NOT NULL DEFAULT 'owner' CHECK (role IN ('owner', 'manager', 'viewer')),
    is_active INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0, 1)),
    created_at TEXT NOT NULL DEFAULT (to_char(NOW() AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS"Z"')),
    updated_at TEXT NOT NULL DEFAULT (to_char(NOW() AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS"Z"'))
);

CREATE TABLE IF NOT EXISTS shops (
    id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
    owner_id BIGINT NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
    name TEXT NOT NULL,
    slug TEXT NOT NULL UNIQUE,
    currency TEXT NOT NULL DEFAULT 'INR' CHECK (length(currency) = 3),
    approval_threshold_paise BIGINT NOT NULL DEFAULT 550000 CHECK (approval_threshold_paise >= 0),
    rent_reserve_paise BIGINT NOT NULL DEFAULT 300000 CHECK (rent_reserve_paise >= 0),
    reserve_protection_mode TEXT NOT NULL DEFAULT 'ADVISORY' CHECK (reserve_protection_mode IN ('ADVISORY', 'PROTECTED')),
    payment_provider TEXT NOT NULL DEFAULT 'LOCAL_SIMULATION' CHECK (payment_provider IN ('LOCAL_SIMULATION', 'RAZORPAYX_TEST')),
    created_at TEXT NOT NULL DEFAULT (to_char(NOW() AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS"Z"')),
    updated_at TEXT NOT NULL DEFAULT (to_char(NOW() AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS"Z"'))
);

CREATE TABLE IF NOT EXISTS app_state (
    shop_id BIGINT PRIMARY KEY REFERENCES shops(id) ON DELETE CASCADE,
    version TEXT NOT NULL,
    baseline_json TEXT,
    updated_at TEXT NOT NULL DEFAULT (to_char(NOW() AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS"Z"'))
);

CREATE TABLE IF NOT EXISTS suppliers (
    id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
    shop_id BIGINT NOT NULL REFERENCES shops(id) ON DELETE CASCADE,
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
    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'inactive')),
    is_demo INTEGER NOT NULL DEFAULT 0 CHECK (is_demo IN (0, 1)),
    notes TEXT,
    created_at TEXT NOT NULL DEFAULT (to_char(NOW() AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS"Z"')),
    updated_at TEXT NOT NULL DEFAULT (to_char(NOW() AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS"Z"')),
    UNIQUE (shop_id, normalized_name)
);

CREATE TABLE IF NOT EXISTS supplier_accounts (
    id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
    supplier_id BIGINT NOT NULL REFERENCES suppliers(id) ON DELETE CASCADE,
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
    owner_confirmed_by BIGINT REFERENCES users(id) ON DELETE SET NULL,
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
    razorpay_owner_confirmed_by BIGINT REFERENCES users(id) ON DELETE SET NULL,
    razorpay_beneficiary_masked TEXT,
    is_demo INTEGER NOT NULL DEFAULT 0 CHECK (is_demo IN (0, 1)),
    created_at TEXT NOT NULL DEFAULT (to_char(NOW() AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS"Z"')),
    updated_at TEXT NOT NULL DEFAULT (to_char(NOW() AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS"Z"')),
    UNIQUE (supplier_id, account_ref)
);

CREATE TABLE IF NOT EXISTS purchase_orders (
    id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
    shop_id BIGINT NOT NULL REFERENCES shops(id) ON DELETE CASCADE,
    supplier_id BIGINT NOT NULL REFERENCES suppliers(id) ON DELETE RESTRICT,
    trusted_account_id BIGINT NOT NULL REFERENCES supplier_accounts(id) ON DELETE RESTRICT,
    po_number TEXT NOT NULL,
    total_paise BIGINT NOT NULL CHECK (total_paise > 0),
    status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'reserved', 'paid', 'cancelled')),
    order_date TEXT NOT NULL DEFAULT (to_char(NOW() AT TIME ZONE 'UTC', 'YYYY-MM-DD')),
    expected_date TEXT,
    notes TEXT,
    is_demo INTEGER NOT NULL DEFAULT 0 CHECK (is_demo IN (0, 1)),
    created_at TEXT NOT NULL DEFAULT (to_char(NOW() AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS"Z"')),
    updated_at TEXT NOT NULL DEFAULT (to_char(NOW() AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS"Z"')),
    UNIQUE (shop_id, po_number)
);

CREATE TABLE IF NOT EXISTS order_items (
    id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
    purchase_order_id BIGINT NOT NULL REFERENCES purchase_orders(id) ON DELETE CASCADE,
    line_no INTEGER NOT NULL DEFAULT 1 CHECK (line_no > 0),
    item_name TEXT NOT NULL,
    description TEXT,
    sku TEXT,
    quantity DOUBLE PRECISION NOT NULL CHECK (quantity > 0),
    unit TEXT NOT NULL DEFAULT 'Piece',
    unit_price_paise BIGINT NOT NULL CHECK (unit_price_paise >= 0),
    line_total_paise BIGINT NOT NULL CHECK (line_total_paise >= 0),
    is_legacy_incomplete INTEGER NOT NULL DEFAULT 0 CHECK (is_legacy_incomplete IN (0, 1)),
    is_demo INTEGER NOT NULL DEFAULT 0 CHECK (is_demo IN (0, 1)),
    created_at TEXT NOT NULL DEFAULT (to_char(NOW() AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS"Z"')),
    updated_at TEXT,
    UNIQUE (purchase_order_id, line_no)
);

CREATE TABLE IF NOT EXISTS goods_received (
    id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
    shop_id BIGINT NOT NULL REFERENCES shops(id) ON DELETE CASCADE,
    purchase_order_id BIGINT NOT NULL REFERENCES purchase_orders(id) ON DELETE RESTRICT,
    order_item_id BIGINT REFERENCES order_items(id) ON DELETE SET NULL,
    grn_number TEXT NOT NULL,
    received_qty DOUBLE PRECISION NOT NULL CHECK (received_qty >= 0),
    condition TEXT NOT NULL DEFAULT 'accepted' CHECK (condition IN ('accepted', 'partial', 'damaged', 'rejected')),
    overall_status TEXT NOT NULL DEFAULT 'Not Received' CHECK (overall_status IN ('Not Received', 'Partially Received', 'Fully Received', 'Rejected')),
    delivery_date TEXT,
    received_by BIGINT REFERENCES users(id) ON DELETE SET NULL,
    received_at TEXT NOT NULL DEFAULT (to_char(NOW() AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS"Z"')),
    notes TEXT,
    is_legacy_incomplete INTEGER NOT NULL DEFAULT 0 CHECK (is_legacy_incomplete IN (0, 1)),
    is_demo INTEGER NOT NULL DEFAULT 0 CHECK (is_demo IN (0, 1)),
    created_at TEXT NOT NULL DEFAULT (to_char(NOW() AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS"Z"')),
    updated_at TEXT,
    UNIQUE (shop_id, grn_number)
);

CREATE TABLE IF NOT EXISTS goods_received_items (
    id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
    goods_received_id BIGINT NOT NULL REFERENCES goods_received(id) ON DELETE CASCADE,
    purchase_order_id BIGINT NOT NULL REFERENCES purchase_orders(id) ON DELETE RESTRICT,
    order_item_id BIGINT NOT NULL REFERENCES order_items(id) ON DELETE RESTRICT,
    received_qty DOUBLE PRECISION NOT NULL CHECK (received_qty >= 0),
    damaged_qty DOUBLE PRECISION NOT NULL DEFAULT 0 CHECK (damaged_qty >= 0),
    accepted_qty DOUBLE PRECISION NOT NULL CHECK (accepted_qty >= 0),
    delivery_status TEXT NOT NULL CHECK (delivery_status IN ('Not Received', 'Partially Received', 'Fully Received', 'Rejected')),
    notes TEXT,
    is_demo INTEGER NOT NULL DEFAULT 0 CHECK (is_demo IN (0, 1)),
    created_at TEXT NOT NULL DEFAULT (to_char(NOW() AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS"Z"')),
    UNIQUE (goods_received_id, order_item_id)
);

CREATE TABLE IF NOT EXISTS invoices (
    id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
    shop_id BIGINT NOT NULL REFERENCES shops(id) ON DELETE CASCADE,
    supplier_id BIGINT REFERENCES suppliers(id) ON DELETE SET NULL,
    purchase_order_id BIGINT REFERENCES purchase_orders(id) ON DELETE SET NULL,
    invoice_number TEXT NOT NULL,
    canonical_invoice_number TEXT NOT NULL,
    supplier_name_raw TEXT NOT NULL,
    po_number_raw TEXT NOT NULL,
    claimed_account_ref TEXT NOT NULL,
    amount_paise BIGINT NOT NULL CHECK (amount_paise >= 0),
    day_label TEXT NOT NULL DEFAULT 'Manual',
    status TEXT NOT NULL CHECK (status IN ('Paid', 'Review', 'Blocked', 'Rejected')),
    reason TEXT NOT NULL,
    action TEXT CHECK (action IS NULL OR action IN ('approve')),
    raw_text TEXT NOT NULL,
    errors_json TEXT NOT NULL DEFAULT '[]',
    suggestions_json TEXT NOT NULL DEFAULT '[]',
    matching_mode TEXT NOT NULL DEFAULT 'legacy_header' CHECK (matching_mode IN ('legacy_header', 'three_way', 'incomplete')),
    three_way_status TEXT NOT NULL DEFAULT 'header_only' CHECK (three_way_status IN ('header_only', 'matched', 'held', 'incomplete', 'not_evaluated')),
    three_way_report_json TEXT NOT NULL DEFAULT '{}',
    is_legacy_incomplete INTEGER NOT NULL DEFAULT 0 CHECK (is_legacy_incomplete IN (0, 1)),
    document_id BIGINT,
    extraction_method TEXT,
    invoice_date TEXT,
    currency TEXT NOT NULL DEFAULT 'INR',
    subtotal_paise BIGINT,
    tax_paise BIGINT,
    discount_paise BIGINT,
    extracted_json TEXT NOT NULL DEFAULT '{}',
    calculated_json TEXT NOT NULL DEFAULT '{}',
    uncertain_fields_json TEXT NOT NULL DEFAULT '[]',
    checks_json TEXT NOT NULL DEFAULT '[]',
    final_decision_label TEXT,
    has_corrections INTEGER NOT NULL DEFAULT 0 CHECK (has_corrections IN (0, 1)),
    source TEXT NOT NULL DEFAULT 'manual' CHECK (source IN ('manual', 'sample_week', 'api', 'legacy_migration')),
    is_demo INTEGER NOT NULL DEFAULT 0 CHECK (is_demo IN (0, 1)),
    created_at TEXT NOT NULL DEFAULT (to_char(NOW() AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS"Z"')),
    updated_at TEXT NOT NULL DEFAULT (to_char(NOW() AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS"Z"'))
);

CREATE TABLE IF NOT EXISTS invoice_items (
    id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
    invoice_id BIGINT NOT NULL REFERENCES invoices(id) ON DELETE CASCADE,
    order_item_id BIGINT REFERENCES order_items(id) ON DELETE SET NULL,
    line_no INTEGER NOT NULL DEFAULT 1 CHECK (line_no > 0),
    item_name TEXT NOT NULL,
    normalized_item_name TEXT,
    description TEXT,
    quantity DOUBLE PRECISION NOT NULL CHECK (quantity > 0),
    unit TEXT NOT NULL DEFAULT 'Piece',
    unit_price_paise BIGINT NOT NULL CHECK (unit_price_paise >= 0),
    line_total_paise BIGINT NOT NULL CHECK (line_total_paise >= 0),
    match_status TEXT NOT NULL DEFAULT 'unmatched' CHECK (match_status IN ('unmatched', 'matched', 'mismatch', 'shortage', 'missing_grn')),
    match_note TEXT,
    is_demo INTEGER NOT NULL DEFAULT 0 CHECK (is_demo IN (0, 1)),
    created_at TEXT NOT NULL DEFAULT (to_char(NOW() AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS"Z"')),
    UNIQUE (invoice_id, line_no)
);

CREATE TABLE IF NOT EXISTS payments (
    id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
    shop_id BIGINT NOT NULL REFERENCES shops(id) ON DELETE CASCADE,
    invoice_id BIGINT NOT NULL REFERENCES invoices(id) ON DELETE RESTRICT,
    purchase_order_id BIGINT NOT NULL REFERENCES purchase_orders(id) ON DELETE RESTRICT,
    supplier_id BIGINT NOT NULL REFERENCES suppliers(id) ON DELETE RESTRICT,
    trusted_account_id BIGINT NOT NULL REFERENCES supplier_accounts(id) ON DELETE RESTRICT,
    payment_ref TEXT NOT NULL UNIQUE,
    provider TEXT NOT NULL DEFAULT 'LOCAL_SIMULATION' CHECK (provider IN ('LOCAL_SIMULATION', 'RAZORPAYX_TEST')),
    beneficiary_id TEXT,
    transfer_id TEXT UNIQUE,
    razorpay_payout_id TEXT UNIQUE,
    idempotency_key TEXT UNIQUE,
    reference_id TEXT UNIQUE,
    payment_mode TEXT,
    beneficiary_snapshot_json TEXT,
    amount_paise BIGINT NOT NULL CHECK (amount_paise > 0),
    currency TEXT NOT NULL DEFAULT 'INR',
    account_ref_snapshot TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'simulated_paid' CHECK (status IN ('simulated_paid', 'processing', 'succeeded', 'failed', 'reversed')),
    provider_status TEXT,
    status_code TEXT,
    transaction_reference TEXT,
    failure_reason TEXT,
    approved_by BIGINT REFERENCES users(id) ON DELETE SET NULL,
    is_demo INTEGER NOT NULL DEFAULT 0 CHECK (is_demo IN (0, 1)),
    paid_at TEXT NOT NULL DEFAULT (to_char(NOW() AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS"Z"')),
    reconciled_at TEXT,
    created_at TEXT NOT NULL DEFAULT (to_char(NOW() AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS"Z"')),
    updated_at TEXT
);

CREATE TABLE IF NOT EXISTS budgets (
    id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
    shop_id BIGINT NOT NULL REFERENCES shops(id) ON DELETE CASCADE,
    period_type TEXT NOT NULL DEFAULT 'weekly' CHECK (period_type IN ('daily', 'weekly', 'monthly')),
    period_start TEXT NOT NULL,
    period_end TEXT NOT NULL,
    limit_paise BIGINT NOT NULL CHECK (limit_paise >= 0),
    approval_threshold_paise BIGINT NOT NULL DEFAULT 550000 CHECK (approval_threshold_paise >= 0),
    reserve_target_paise BIGINT NOT NULL DEFAULT 300000 CHECK (reserve_target_paise >= 0),
    reserve_protection_mode TEXT NOT NULL DEFAULT 'ADVISORY' CHECK (reserve_protection_mode IN ('ADVISORY', 'PROTECTED')),
    is_active INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0, 1)),
    is_demo INTEGER NOT NULL DEFAULT 0 CHECK (is_demo IN (0, 1)),
    created_at TEXT NOT NULL DEFAULT (to_char(NOW() AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS"Z"')),
    updated_at TEXT NOT NULL DEFAULT (to_char(NOW() AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS"Z"')),
    UNIQUE (shop_id, period_type, period_start, period_end)
);

CREATE TABLE IF NOT EXISTS approvals (
    id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
    shop_id BIGINT NOT NULL REFERENCES shops(id) ON DELETE CASCADE,
    invoice_id BIGINT NOT NULL REFERENCES invoices(id) ON DELETE CASCADE,
    requested_amount_paise BIGINT NOT NULL CHECK (requested_amount_paise > 0),
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'approved', 'rejected', 'cancelled')),
    reason TEXT NOT NULL,
    approval_reason TEXT DEFAULT 'above_threshold',
    reserve_shortage_paise BIGINT NOT NULL DEFAULT 0,
    reserve_override_acknowledged INTEGER NOT NULL DEFAULT 0 CHECK (reserve_override_acknowledged IN (0, 1)),
    decision_note TEXT,
    decided_by BIGINT REFERENCES users(id) ON DELETE SET NULL,
    requested_at TEXT NOT NULL DEFAULT (to_char(NOW() AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS"Z"')),
    decided_at TEXT,
    is_demo INTEGER NOT NULL DEFAULT 0 CHECK (is_demo IN (0, 1)),
    created_at TEXT NOT NULL DEFAULT (to_char(NOW() AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS"Z"')),
    updated_at TEXT NOT NULL DEFAULT (to_char(NOW() AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS"Z"'))
);

CREATE TABLE IF NOT EXISTS audit_logs (
    id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
    shop_id BIGINT NOT NULL REFERENCES shops(id) ON DELETE CASCADE,
    invoice_id BIGINT REFERENCES invoices(id) ON DELETE SET NULL,
    purchase_order_id BIGINT REFERENCES purchase_orders(id) ON DELETE SET NULL,
    payment_id BIGINT REFERENCES payments(id) ON DELETE SET NULL,
    actor_user_id BIGINT REFERENCES users(id) ON DELETE SET NULL,
    event_type TEXT NOT NULL,
    day_label TEXT NOT NULL DEFAULT '',
    invoice_number TEXT NOT NULL DEFAULT '',
    amount_paise BIGINT NOT NULL DEFAULT 0 CHECK (amount_paise >= 0),
    decision TEXT NOT NULL,
    reason TEXT NOT NULL,
    metadata_json TEXT NOT NULL DEFAULT '{}',
    is_demo INTEGER NOT NULL DEFAULT 0 CHECK (is_demo IN (0, 1)),
    created_at TEXT NOT NULL DEFAULT (to_char(NOW() AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS"Z"'))
);

CREATE TABLE IF NOT EXISTS invoice_documents (
    id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
    shop_id BIGINT NOT NULL REFERENCES shops(id) ON DELETE CASCADE,
    invoice_id BIGINT REFERENCES invoices(id) ON DELETE SET NULL,
    original_filename TEXT NOT NULL,
    stored_filename TEXT NOT NULL UNIQUE,
    mime_type TEXT NOT NULL,
    size_bytes BIGINT NOT NULL CHECK (size_bytes > 0),
    sha256 TEXT NOT NULL,
    page_count INTEGER NOT NULL DEFAULT 1 CHECK (page_count > 0),
    extraction_method TEXT NOT NULL,
    extracted_json TEXT NOT NULL DEFAULT '{}',
    calculated_json TEXT NOT NULL DEFAULT '{}',
    uncertain_fields_json TEXT NOT NULL DEFAULT '[]',
    warnings_json TEXT NOT NULL DEFAULT '[]',
    consent_given INTEGER NOT NULL DEFAULT 0 CHECK (consent_given IN (0, 1)),
    is_demo INTEGER NOT NULL DEFAULT 0 CHECK (is_demo IN (0, 1)),
    created_at TEXT NOT NULL DEFAULT (to_char(NOW() AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS"Z"'))
);

CREATE TABLE IF NOT EXISTS invoice_corrections (
    id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
    shop_id BIGINT NOT NULL REFERENCES shops(id) ON DELETE CASCADE,
    invoice_id BIGINT NOT NULL REFERENCES invoices(id) ON DELETE CASCADE,
    document_id BIGINT REFERENCES invoice_documents(id) ON DELETE SET NULL,
    field_name TEXT NOT NULL,
    original_value TEXT,
    corrected_value TEXT,
    reason TEXT NOT NULL,
    is_sensitive INTEGER NOT NULL DEFAULT 0 CHECK (is_sensitive IN (0, 1)),
    corrected_by BIGINT REFERENCES users(id) ON DELETE SET NULL,
    created_at TEXT NOT NULL DEFAULT (to_char(NOW() AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS"Z"'))
);

CREATE TABLE IF NOT EXISTS evaluation_runs (
    id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
    shop_id BIGINT NOT NULL REFERENCES shops(id) ON DELETE CASCADE,
    dataset_id TEXT NOT NULL,
    dataset_version TEXT NOT NULL,
    budget_limit_paise BIGINT NOT NULL,
    approval_threshold_paise BIGINT NOT NULL,
    reserve_target_paise BIGINT NOT NULL,
    provider_used TEXT NOT NULL,
    metrics_json TEXT NOT NULL,
    scenarios_json TEXT NOT NULL,
    started_at TEXT NOT NULL,
    completed_at TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (to_char(NOW() AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS"Z"'))
);

CREATE TABLE IF NOT EXISTS evaluation_manual_sessions (
    id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
    shop_id BIGINT NOT NULL REFERENCES shops(id) ON DELETE CASCADE,
    dataset_id TEXT NOT NULL,
    dataset_version TEXT NOT NULL,
    reviewer_name TEXT NOT NULL DEFAULT 'Human Reviewer',
    answers_json TEXT NOT NULL,
    metrics_json TEXT NOT NULL,
    scenarios_json TEXT NOT NULL,
    started_at TEXT NOT NULL,
    completed_at TEXT NOT NULL,
    duration_seconds INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT (to_char(NOW() AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS"Z"'))
);

CREATE TABLE IF NOT EXISTS invoice_annotations (
    id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
    shop_id BIGINT NOT NULL REFERENCES shops(id) ON DELETE CASCADE,
    invoice_id BIGINT NOT NULL UNIQUE REFERENCES invoices(id) ON DELETE CASCADE,
    expected_decision TEXT NOT NULL CHECK (expected_decision IN ('Pay', 'Block', 'Hold', 'Approve')),
    notes TEXT,
    annotated_by BIGINT REFERENCES users(id) ON DELETE SET NULL,
    created_at TEXT NOT NULL DEFAULT (to_char(NOW() AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS"Z"')),
    updated_at TEXT NOT NULL DEFAULT (to_char(NOW() AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS"Z"'))
);

CREATE INDEX IF NOT EXISTS idx_suppliers_shop ON suppliers(shop_id);
CREATE UNIQUE INDEX IF NOT EXISTS idx_suppliers_code ON suppliers(supplier_code) WHERE supplier_code IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_supplier_accounts_supplier ON supplier_accounts(supplier_id);
CREATE UNIQUE INDEX IF NOT EXISTS idx_supplier_accounts_rzp_fa ON supplier_accounts(razorpay_fund_account_id) WHERE razorpay_fund_account_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_po_shop_status ON purchase_orders(shop_id, status);
CREATE INDEX IF NOT EXISTS idx_po_supplier ON purchase_orders(supplier_id);
CREATE INDEX IF NOT EXISTS idx_order_items_po ON order_items(purchase_order_id);
CREATE INDEX IF NOT EXISTS idx_grn_po ON goods_received(purchase_order_id);
CREATE INDEX IF NOT EXISTS idx_grn_items_order_item ON goods_received_items(order_item_id);
CREATE INDEX IF NOT EXISTS idx_invoices_shop_status ON invoices(shop_id, status);
CREATE INDEX IF NOT EXISTS idx_invoices_canonical ON invoices(shop_id, supplier_name_raw, canonical_invoice_number);
CREATE INDEX IF NOT EXISTS idx_invoices_po_raw ON invoices(shop_id, po_number_raw);
CREATE INDEX IF NOT EXISTS idx_invoice_items_invoice ON invoice_items(invoice_id);
CREATE INDEX IF NOT EXISTS idx_invoice_documents_shop ON invoice_documents(shop_id, created_at);
CREATE INDEX IF NOT EXISTS idx_invoice_corrections_invoice ON invoice_corrections(invoice_id, created_at);
CREATE INDEX IF NOT EXISTS idx_payments_shop_paid_at ON payments(shop_id, paid_at);
CREATE UNIQUE INDEX IF NOT EXISTS idx_payments_unique_active_po ON payments(purchase_order_id) WHERE status IN ('simulated_paid', 'processing', 'succeeded');
CREATE UNIQUE INDEX IF NOT EXISTS idx_payments_unique_active_invoice ON payments(invoice_id) WHERE status IN ('simulated_paid', 'processing', 'succeeded');
CREATE UNIQUE INDEX IF NOT EXISTS idx_budgets_active_weekly ON budgets(shop_id) WHERE is_active = 1 AND period_type = 'weekly';
CREATE INDEX IF NOT EXISTS idx_approvals_shop_status ON approvals(shop_id, status);
CREATE UNIQUE INDEX IF NOT EXISTS idx_approvals_unique_pending_invoice ON approvals(invoice_id) WHERE status = 'pending';
CREATE INDEX IF NOT EXISTS idx_audit_logs_shop_created ON audit_logs(shop_id, created_at);
CREATE INDEX IF NOT EXISTS idx_audit_logs_invoice ON audit_logs(invoice_id);
CREATE INDEX IF NOT EXISTS idx_audit_logs_event ON audit_logs(event_type);
"""


_PG_INITIALIZED_URLS: set[str] = set()


def _pg_columns(con: PgConnection, table_name: str) -> set[str]:
    rows = con.execute(
        """
        SELECT column_name
        FROM information_schema.columns
        WHERE table_schema = 'public' AND table_name = ?
        """,
        (table_name,),
    ).fetchall()
    return {str(r["column_name"]) for r in rows}


def _reconcile_existing_pg_schema(con: PgConnection) -> list[str]:
    """Non-destructively align an existing PostgreSQL DB with schema v9 (never drops data)."""
    actions: list[str] = []

    # 1. Align users table (full_name, email, role check).
    user_cols = _pg_columns(con, "users")
    if "full_name" not in user_cols:
        con.execute("ALTER TABLE users ADD COLUMN full_name TEXT")
        if "display_name" in user_cols:
            con.execute("UPDATE users SET full_name = COALESCE(NULLIF(display_name, ''), username)")
        else:
            con.execute("UPDATE users SET full_name = username")
        con.execute("ALTER TABLE users ALTER COLUMN full_name SET NOT NULL")
        actions.append("users.full_name added & backfilled")
    if "display_name" in user_cols:
        con.execute("ALTER TABLE users ALTER COLUMN display_name DROP NOT NULL")
        actions.append("users.display_name made nullable")
    if "email" not in user_cols:
        con.execute("ALTER TABLE users ADD COLUMN email TEXT")
        actions.append("users.email added")
    con.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_users_email_unique ON users(email) WHERE email IS NOT NULL")

    # Allow 'manager' in users.role CHECK if old table used 'staff'.
    chk_rows = con.execute(
        """
        SELECT conname, pg_get_constraintdef(oid) AS def
        FROM pg_constraint
        WHERE conrelid = 'users'::regclass AND contype = 'c'
        """
    ).fetchall()
    for cr in chk_rows:
        if "role" in str(cr["def"]) and "manager" not in str(cr["def"]):
            con.execute(f"ALTER TABLE users DROP CONSTRAINT {cr['conname']}")
            con.execute("ALTER TABLE users ADD CONSTRAINT users_role_check CHECK (role IN ('owner', 'manager', 'viewer'))")
            actions.append("users.role check updated")

    # 2. Align invoice_documents.consent_given.
    doc_cols = _pg_columns(con, "invoice_documents")
    if "consent_given" not in doc_cols:
        con.execute("ALTER TABLE invoice_documents ADD COLUMN consent_given INTEGER NOT NULL DEFAULT 0 CHECK (consent_given IN (0, 1))")
        if "user_consented_external" in doc_cols:
            con.execute("UPDATE invoice_documents SET consent_given = COALESCE(user_consented_external, 0)")
        actions.append("invoice_documents.consent_given added")

    # 3. Restore missing unique constraints as idempotent unique indexes.
    con.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_order_items_unique_line ON order_items(purchase_order_id, line_no)")
    con.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_invoice_items_unique_line ON invoice_items(invoice_id, line_no)")
    con.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_budgets_unique_period ON budgets(shop_id, period_type, period_start, period_end)")
    return actions


def init_postgres_db(database_url: str, *, force: bool = False) -> dict[str, Any]:
    """Idempotently initialize/repair schema v9 and seed synthetic demo data once on PostgreSQL."""
    import database as db_mod

    norm_url = normalize_postgres_url(database_url)
    if not force and norm_url in _PG_INITIALIZED_URLS:
        return {"backend": "postgresql", "schema_version": SCHEMA_VERSION, "cached": True}

    now = db_mod.utc_now()
    with pg_transaction(norm_url) as con:
        con.executescript(PG_SCHEMA_SQL)
        repair_actions = _reconcile_existing_pg_schema(con)

        applied = {int(r["version"]) for r in con.execute("SELECT version FROM schema_migrations").fetchall()}
        migration_names = [
            (1, "create_relational_schema"),
            (2, "seed_and_migrate_legacy_shop"),
            (3, "supplier_verification_grn_items_three_way_foundation"),
            (4, "invoice_documents_corrections_gemini_foundation"),
            (5, "cashfree_sandbox_payouts_and_beneficiary_mapping"),
            (6, "razorpayx_test_mode_payouts_and_mapping"),
            (7, "consolidate_razorpayx_remove_cashfree"),
            (8, "rp1_evaluation_dashboard_tables"),
            (9, "predictive_cashflow_protection"),
        ]
        newly_applied = 0
        for ver, name in migration_names:
            if ver not in applied:
                con.execute(
                    "INSERT INTO schema_migrations (version, name, applied_at) VALUES (?, ?, ?) ON CONFLICT (version) DO NOTHING",
                    (ver, name, now),
                )
                newly_applied += 1

        # Seed synthetic demo foundation ONLY when no shop exists yet (prevents repeated seeding on every request).
        existing_shop = con.execute("SELECT id, owner_id FROM shops ORDER BY id LIMIT 1").fetchone()
        if existing_shop is None:
            owner_id, shop_id = db_mod._seed_demo_foundation(con, now)  # type: ignore[arg-type]
        else:
            owner_id = int(existing_shop["owner_id"])
            shop_id = int(existing_shop["id"])

        if newly_applied > 0 or repair_actions:
            db_mod.log_audit(
                con,  # type: ignore[arg-type]
                shop_id,
                actor_user_id=owner_id,
                event_type="migration",
                day_label="System",
                decision="Migrated",
                reason=(
                    f"PostgreSQL schema v{SCHEMA_VERSION} verified/aligned. "
                    + (f"Repairs: {', '.join(repair_actions)}." if repair_actions else "Fresh synthetic demo seed.")
                ),
                is_demo=1,
                created_at=now,
            )

    _PG_INITIALIZED_URLS.add(norm_url)
    return {
        "backend": "postgresql",
        "schema_version": SCHEMA_VERSION,
        "migrations_applied": newly_applied,
        "repair_actions": repair_actions,
        "owner_id": owner_id,
        "shop_id": shop_id,
    }
