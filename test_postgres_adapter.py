"""Unit & integration tests for PostgreSQL adapter, URL normalization, and cloud guards."""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi import HTTPException

import app
import database
import postgres_db


class PostgresAdapterAndCloudTests(unittest.TestCase):
    def test_url_normalization_adds_sslmode_for_remote_render_host(self):
        u1 = postgres_db.normalize_postgres_url("postgres://user:pass@dpg-abc.oregon-postgres.render.com/mydb")
        self.assertTrue(u1.startswith("postgresql://"))
        self.assertIn("sslmode=require", u1)

        u2 = postgres_db.normalize_postgres_url("postgresql://user:pass@localhost:5432/mydb")
        self.assertNotIn("sslmode=require", u2)

        with self.assertRaises(ValueError):
            postgres_db.normalize_postgres_url("mysql://user:pass@host/db")

    def test_sql_translation_preserves_literals_and_adds_returning_id(self):
        sql, ret = postgres_db._translate_sql("INSERT INTO suppliers (name, notes) VALUES (?, 'What? Really?')")
        self.assertTrue(ret)
        self.assertEqual(sql, "INSERT INTO suppliers (name, notes) VALUES (%s, 'What? Really?') RETURNING id")

        sql2, ret2 = postgres_db._translate_sql("INSERT OR IGNORE INTO approvals (invoice_id, reason) VALUES (?, ?)")
        self.assertTrue(ret2)
        self.assertIn("ON CONFLICT DO NOTHING", sql2)
        self.assertIn("RETURNING id", sql2)

        sql3, ret3 = postgres_db._translate_sql("PRAGMA foreign_keys = ON")
        self.assertFalse(ret3)
        self.assertEqual(sql3, "")

    def test_pgrow_compatibility(self):
        r = postgres_db.PgRow(["id", "name", "amount_paise"], (1, "Shree", 50000))
        self.assertEqual(r["id"], 1)
        self.assertEqual(r[1], "Shree")
        self.assertEqual(r.keys(), ["id", "name", "amount_paise"])
        self.assertEqual(dict(r), {"id": 1, "name": "Shree", "amount_paise": 50000})

    def test_never_falls_back_to_sqlite_when_database_url_fails(self):
        with (
            patch.dict(os.environ, {"DATABASE_URL": "postgresql://bad:bad@invalid.local:5432/nope"}, clear=False),
            patch.object(postgres_db, "init_postgres_db", side_effect=RuntimeError("PG unreachable")),
        ):
            with self.assertRaises(RuntimeError):
                database.init_db(database.DEFAULT_DB_PATH)

    def test_cloud_mode_disables_external_razorpayx_payouts(self):
        with tempfile.TemporaryDirectory() as tmp:
            old_db = app.db
            app.db = Path(tmp) / "cloud_guard.sqlite3"
            try:
                database.init_db(app.db, backup_dir=Path(tmp) / "backups")
                with patch.dict(os.environ, {"DISABLE_EXTERNAL_PAYOUTS": "true"}, clear=False):
                    self.assertTrue(app._external_payouts_disabled())
                    with self.assertRaises(HTTPException) as ctx:
                        app.update_payment_provider(app.PaymentProviderUpdate(provider="RAZORPAYX_TEST"))
                    self.assertEqual(ctx.exception.status_code, 403)
                    meta = app.api_meta()
                    self.assertTrue(meta["cloud_payouts_disabled"])
                with patch.dict(os.environ, {"DISABLE_CLOUD_UPLOADS": "true"}, clear=False):
                    self.assertTrue(app._cloud_uploads_disabled())
                    self.assertTrue(app.api_meta()["cloud_uploads_disabled"])
                    with self.assertRaises(HTTPException) as uctx:
                        app.extract_invoice_document(file=None)  # type: ignore[arg-type]
                    self.assertEqual(uctx.exception.status_code, 503)
            finally:
                app.db = old_db


if __name__ == "__main__":
    unittest.main()
