"""
app/config.py
=============================================================================
WHAT THIS FILE IS
    The only place settings come from. It loads the .env file (which is never
    committed to git) and exposes every key and business rule as a plain
    variable, so no secret is ever hard-coded anywhere else in the project.

WHAT IT CONTROLS
    * Stripe keys ............ money in
    * Modern Treasury keys ... money out
    * QuickBooks OAuth keys .. the ERP / system of record
    * DB_PATH ................ where the SQLite file lives
    * WIRE_THRESHOLD_CENTS ... above this amount a bill is paid by wire, not ACH
    * VENDOR_HOLD_DAYS ....... how long a vendor is held after a bank change

    Other modules read these as `config.NAME` at call time (not copied at import
    time), which lets the tests point the app at a temporary database and fake
    secrets without touching your real .env.

HOW TO TEST IT YOURSELF
    cp .env.example .env                       # fill in sandbox keys
    python -c "from app import config; print(config.summary())"
    -> prints which settings are present, with every secret masked.
=============================================================================
"""

import os
from pathlib import Path

from dotenv import load_dotenv

# -----------------------------------------------------------------------------
# Locate the project root and load .env from there (works no matter which
# folder you start uvicorn, pytest or a script from).
# -----------------------------------------------------------------------------
PROJECT_ROOT = Path(__file__).resolve().parent.parent
load_dotenv(PROJECT_ROOT / ".env")


# -----------------------------------------------------------------------------
# Small helpers so a missing or blank variable falls back to a safe default
# instead of crashing at import time (the tests run with no .env at all).
# -----------------------------------------------------------------------------
def _get(name: str, default: str = "") -> str:
    value = os.getenv(name, "").strip()
    return value if value else default


def _get_int(name: str, default: int) -> int:
    raw = _get(name)
    return int(raw) if raw else default


def _get_path(name: str, default: Path) -> Path:
    """Relative paths in .env (e.g. data/arap.db) are resolved from the project root."""
    raw = _get(name)
    path = Path(raw) if raw else default
    return path if path.is_absolute() else PROJECT_ROOT / path


# -----------------------------------------------------------------------------
# Money in: Stripe (test mode keys start with sk_test_ / whsec_)
# -----------------------------------------------------------------------------
STRIPE_SECRET_KEY = _get("STRIPE_SECRET_KEY")
STRIPE_WEBHOOK_SECRET = _get("STRIPE_WEBHOOK_SECRET")   # printed by `stripe listen`
STRIPE_DAYS_UNTIL_DUE = _get_int("STRIPE_DAYS_UNTIL_DUE", 30)

# -----------------------------------------------------------------------------
# Money out: Modern Treasury sandbox
# -----------------------------------------------------------------------------
MT_ORG_ID = _get("MT_ORG_ID")
MT_API_KEY = _get("MT_API_KEY")
MT_WEBHOOK_KEY = _get("MT_WEBHOOK_KEY")                 # used for HMAC verification
MT_INTERNAL_ACCOUNT_ID = _get("MT_INTERNAL_ACCOUNT_ID") # the account we pay FROM

# -----------------------------------------------------------------------------
# ERP: QuickBooks Online sandbox (OAuth 2.0, Accounting scope only)
# -----------------------------------------------------------------------------
QBO_CLIENT_ID = _get("QBO_CLIENT_ID")
QBO_CLIENT_SECRET = _get("QBO_CLIENT_SECRET")
QBO_REDIRECT_URI = _get("QBO_REDIRECT_URI", "http://localhost:8000/qbo/callback")
QBO_ENVIRONMENT = _get("QBO_ENVIRONMENT", "sandbox")
QBO_REALM_ID = _get("QBO_REALM_ID")                     # sandbox company ID
QBO_BANK_ACCOUNT_ID = _get("QBO_BANK_ACCOUNT_ID")       # QBO bank account bills are paid from
QBO_MINOR_VERSION = _get_int("QBO_MINOR_VERSION", 75)   # Intuit's minimum supported
QBO_TOKEN_FILE = _get_path("QBO_TOKEN_FILE", PROJECT_ROOT / "data" / ".qbo_tokens.json")

# -----------------------------------------------------------------------------
# Local data and business rules
# -----------------------------------------------------------------------------
DB_PATH = _get_path("DB_PATH", PROJECT_ROOT / "data" / "arap.db")
WIRE_THRESHOLD_CENTS = _get_int("WIRE_THRESHOLD_CENTS", 2_500_000)   # $25,000.00
VENDOR_HOLD_DAYS = _get_int("VENDOR_HOLD_DAYS", 7)
STUCK_AFTER_DAYS = _get_int("STUCK_AFTER_DAYS", 3)

# Base URL of this API, used by the MCP server (AI assistant) to call reports.
API_BASE_URL = _get("API_BASE_URL", "http://localhost:8000")


# -----------------------------------------------------------------------------
# Debug helper: shows which settings are configured WITHOUT printing secrets.
# -----------------------------------------------------------------------------
def _mask(value: str) -> str:
    if not value:
        return "(missing)"
    return value[:4] + "..." + value[-2:] if len(value) > 8 else "****"


def summary() -> dict:
    return {
        "STRIPE_SECRET_KEY": _mask(STRIPE_SECRET_KEY),
        "STRIPE_WEBHOOK_SECRET": _mask(STRIPE_WEBHOOK_SECRET),
        "MT_ORG_ID": _mask(MT_ORG_ID),
        "MT_API_KEY": _mask(MT_API_KEY),
        "MT_WEBHOOK_KEY": _mask(MT_WEBHOOK_KEY),
        "MT_INTERNAL_ACCOUNT_ID": _mask(MT_INTERNAL_ACCOUNT_ID),
        "QBO_CLIENT_ID": _mask(QBO_CLIENT_ID),
        "QBO_CLIENT_SECRET": _mask(QBO_CLIENT_SECRET),
        "QBO_REALM_ID": QBO_REALM_ID or "(missing)",
        "QBO_BANK_ACCOUNT_ID": QBO_BANK_ACCOUNT_ID or "(missing)",
        "QBO_ENVIRONMENT": QBO_ENVIRONMENT,
        "DB_PATH": str(DB_PATH),
        "WIRE_THRESHOLD_CENTS": WIRE_THRESHOLD_CENTS,
        "VENDOR_HOLD_DAYS": VENDOR_HOLD_DAYS,
    }
