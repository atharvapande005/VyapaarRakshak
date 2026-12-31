"""Vercel serverless Python entrypoint for VyapaarRakshak FastAPI."""
from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# Enforce cloud safety guards even if env vars are omitted.
os.environ.setdefault("DISABLE_EXTERNAL_PAYOUTS", "true")
os.environ.setdefault("DISABLE_CLOUD_UPLOADS", "true")

from app import app  # noqa: E402, F401
