#!/usr/bin/env python3
"""Consierge acquisition and activation API.

The service intentionally has a small dependency surface: Python's standard
library and SQLite. External credentials remain in the process environment.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict, deque
from datetime import datetime, timedelta, timezone
from http import HTTPStatus
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any


HOST = os.getenv("CONSIERGE_HOST", "127.0.0.1")
PORT = int(os.getenv("CONSIERGE_PORT", "8140"))
DB_PATH = Path(os.getenv("CONSIERGE_DB", "/var/lib/consierge/consierge.sqlite3"))
PUBLIC_BASE_URL = os.getenv(
    "CONSIERGE_PUBLIC_BASE_URL", "https://www.undistracted.one/consierge/"
).rstrip("/") + "/"
COOKIE_NAME = "consierge_session"
SESSION_TTL = 60 * 60 * 24 * 30
APP_SECRET = os.getenv("CONSIERGE_APP_SECRET", "")
HERMES_URL = os.getenv(
    "HERMES_URL", "http://127.0.0.1:8642/v1/chat/completions"
)
HERMES_API_KEY = os.getenv("HERMES_API_KEY", "")
COMPOSIO_API_KEY = os.getenv("COMPOSIO_API_KEY", "")
COMPOSIO_AUTH_CONFIGS = {
    "google": os.getenv("COMPOSIO_GOOGLE_AUTH_CONFIG_ID", ""),
    "microsoft": os.getenv("COMPOSIO_MICROSOFT_AUTH_CONFIG_ID", ""),
}
COMPOSIO_TOOLKITS = {"google": "googlecalendar", "microsoft": "outlook"}
# Extra connectors: "provider:toolkit:auth_config_id,..."
for entry in os.getenv("COMPOSIO_EXTRA_CONNECTORS", "").split(","):
    parts = entry.strip().split(":")
    if len(parts) == 3 and all(parts):
        COMPOSIO_AUTH_CONFIGS[parts[0].lower()] = parts[2]
        COMPOSIO_TOOLKITS[parts[0].lower()] = parts[1]
DODO_CHECKOUT_URL = os.getenv("DODO_CHECKOUT_URL", "")
STRIPE_SECRET_KEY = os.getenv("STRIPE_SECRET_KEY", "")
STRIPE_API_VERSION = os.getenv("STRIPE_API_VERSION", "2026-02-25.clover")
STRIPE_API_BASE_URL = os.getenv(
    "STRIPE_API_BASE_URL", "https://api.stripe.com/v1"
).rstrip("/")
STRIPE_WEBHOOK_SECRET = os.getenv("STRIPE_WEBHOOK_SECRET", "")
STRIPE_PRODUCT_ID = os.getenv("STRIPE_PRODUCT_ID", "")
STRIPE_PRICE_ID = os.getenv("STRIPE_PRICE_ID", "")
STRIPE_PRICE_LOOKUP_KEY = os.getenv(
    "STRIPE_PRICE_LOOKUP_KEY", "consierge_founding_access_eur_4900"
)
STRIPE_LIVE_MODE_REQUIRED = os.getenv("STRIPE_LIVE_MODE_REQUIRED", "true").lower() not in (
    "0",
    "false",
    "no",
)
FOUNDING_OFFER_ID = "founding_access_90_day"
FOUNDING_PRICE_CENTS = int(os.getenv("FOUNDING_PRICE_CENTS", "4900"))
FOUNDING_CURRENCY = os.getenv("FOUNDING_CURRENCY", "eur").lower()
AGENTPHONE_API_KEY = os.getenv("AGENTPHONE_API_KEY", "")
AGENTPHONE_BASE_URL = os.getenv("AGENTPHONE_BASE_URL", "https://api.agentphone.ai/v1").rstrip("/")
AGENTPHONE_AGENT_ID = os.getenv("AGENTPHONE_AGENT_ID", "")
AGENTPHONE_NUMBER_ID = os.getenv("AGENTPHONE_NUMBER_ID", "")
AGENTPHONE_PHONE_NUMBER = os.getenv("AGENTPHONE_PHONE_NUMBER", "")
AGENTPHONE_WEBHOOK_SECRET = os.getenv("AGENTPHONE_WEBHOOK_SECRET", "")
TWILIO_ACCOUNT_SID = os.getenv("TWILIO_ACCOUNT_SID", "")
TWILIO_AUTH_TOKEN = os.getenv("TWILIO_AUTH_TOKEN", "")
TWILIO_PHONE_NUMBER = os.getenv("TWILIO_PHONE_NUMBER", "")
TWILIO_API_BASE_URL = os.getenv(
    "TWILIO_API_BASE_URL", "https://api.twilio.com/2010-04-01"
).rstrip("/")
ELEVENLABS_API_KEY = os.getenv("ELEVENLABS_API_KEY", "")
ELEVENLABS_VOICE_ID = os.getenv("ELEVENLABS_VOICE_ID", "21m00Tcm4TlvDq8ikWAM")
ELEVENLABS_MODEL_ID = os.getenv("ELEVENLABS_MODEL_ID", "eleven_turbo_v2_5")
ELEVENLABS_TTS_URL = os.getenv(
    "ELEVENLABS_TTS_URL", "https://api.elevenlabs.io/v1/text-to-speech"
)
VOICE_AUDIO_DIR = Path(os.getenv("CONSIERGE_AUDIO_DIR", str(DB_PATH.parent / "audio")))
EVENING_CHECKIN_HOUR_UTC = int(os.getenv("EVENING_CHECKIN_HOUR_UTC", "18"))
ADMIN_EMAILS = {
    email.strip().lower()
    for email in os.getenv(
        "CONSIERGE_ADMIN_EMAILS", "ivan.glushenkov.data@gmail.com"
    ).split(",")
    if email.strip()
}
GOOGLE_OAUTH_CLIENT_ID = os.getenv("GOOGLE_OAUTH_CLIENT_ID", "")
GOOGLE_OAUTH_CLIENT_SECRET = os.getenv("GOOGLE_OAUTH_CLIENT_SECRET", "")
GOOGLE_OAUTH_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_OAUTH_TOKEN_URL = os.getenv(
    "GOOGLE_OAUTH_TOKEN_URL", "https://oauth2.googleapis.com/token"
)
GOOGLE_OAUTH_USERINFO_URL = os.getenv(
    "GOOGLE_OAUTH_USERINFO_URL", "https://openidconnect.googleapis.com/v1/userinfo"
)

EMAIL_RE = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]+$")
rate_windows: dict[str, deque[float]] = defaultdict(deque)


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def connect_db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def init_db() -> None:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    with connect_db() as db:
        db.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
              id TEXT PRIMARY KEY,
              email TEXT NOT NULL UNIQUE COLLATE NOCASE,
              name TEXT NOT NULL,
              password_hash TEXT NOT NULL,
              password_salt TEXT NOT NULL,
              created_at TEXT NOT NULL,
              activated_at TEXT,
              phone TEXT
            );
            CREATE TABLE IF NOT EXISTS sessions (
              token_hash TEXT PRIMARY KEY,
              user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
              created_at TEXT NOT NULL,
              expires_at INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS events (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              user_id TEXT REFERENCES users(id) ON DELETE SET NULL,
              anonymous_id TEXT,
              event_type TEXT NOT NULL,
              details TEXT NOT NULL DEFAULT '{}',
              created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_events_type_time
              ON events(event_type, created_at);
            CREATE TABLE IF NOT EXISTS briefings (
              id TEXT PRIMARY KEY,
              user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
              request TEXT NOT NULL,
              location TEXT,
              response TEXT NOT NULL,
              weather TEXT NOT NULL DEFAULT '{}',
              hermes_used INTEGER NOT NULL DEFAULT 0,
              created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS integrations (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
              provider TEXT NOT NULL,
              status TEXT NOT NULL,
              connected_account_id TEXT,
              created_at TEXT NOT NULL,
              updated_at TEXT NOT NULL,
              UNIQUE(user_id, provider)
            );
            CREATE TABLE IF NOT EXISTS oauth_states (
              state_hash TEXT PRIMARY KEY,
              user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
              provider TEXT NOT NULL,
              expires_at INTEGER NOT NULL,
              created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS login_states (
              state_hash TEXT PRIMARY KEY,
              expires_at INTEGER NOT NULL,
              created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS call_turns (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
              call_id TEXT NOT NULL,
              provider TEXT NOT NULL,
              transcript TEXT NOT NULL,
              reply TEXT NOT NULL,
              hermes_used INTEGER NOT NULL DEFAULT 0,
              created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS payments (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
              provider TEXT NOT NULL,
              provider_reference TEXT NOT NULL UNIQUE,
              amount_cents INTEGER NOT NULL,
              currency TEXT NOT NULL,
              status TEXT NOT NULL,
              offer_id TEXT,
              livemode INTEGER NOT NULL DEFAULT 0,
              customer_reference TEXT,
              payment_intent_reference TEXT,
              refunded_cents INTEGER NOT NULL DEFAULT 0,
              disputed INTEGER NOT NULL DEFAULT 0,
              dispute_reference TEXT,
              created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS entitlements (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
              offer_id TEXT NOT NULL,
              source_payment_reference TEXT NOT NULL,
              status TEXT NOT NULL,
              starts_at TEXT NOT NULL,
              ends_at TEXT NOT NULL,
              created_at TEXT NOT NULL,
              updated_at TEXT NOT NULL,
              UNIQUE(user_id, offer_id)
            );
            CREATE TABLE IF NOT EXISTS waitlist (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              email TEXT NOT NULL UNIQUE COLLATE NOCASE,
              created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS processed_webhooks (
              webhook_id TEXT PRIMARY KEY,
              created_at TEXT NOT NULL
            );
            """
        )
        columns = {row["name"] for row in db.execute("PRAGMA table_info(users)")}
        if "phone" not in columns:
            db.execute("ALTER TABLE users ADD COLUMN phone TEXT")
        if "phone_verified_at" not in columns:
            db.execute("ALTER TABLE users ADD COLUMN phone_verified_at TEXT")
        if "daily_call_hour_utc" not in columns:
            db.execute("ALTER TABLE users ADD COLUMN daily_call_hour_utc INTEGER")
        db.execute(
            "CREATE TABLE IF NOT EXISTS phone_verifications ("
            "user_id TEXT PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,"
            "phone TEXT NOT NULL, code_hash TEXT NOT NULL,"
            "attempts INTEGER NOT NULL DEFAULT 0,"
            "expires_at INTEGER NOT NULL, created_at TEXT NOT NULL)"
        )
        payment_columns = {
            row["name"] for row in db.execute("PRAGMA table_info(payments)")
        }
        if "offer_id" not in payment_columns:
            db.execute("ALTER TABLE payments ADD COLUMN offer_id TEXT")
        if "livemode" not in payment_columns:
            db.execute(
                "ALTER TABLE payments ADD COLUMN livemode INTEGER NOT NULL DEFAULT 0"
            )
        if "customer_reference" not in payment_columns:
            db.execute("ALTER TABLE payments ADD COLUMN customer_reference TEXT")
        if "payment_intent_reference" not in payment_columns:
            db.execute("ALTER TABLE payments ADD COLUMN payment_intent_reference TEXT")
        if "refunded_cents" not in payment_columns:
            db.execute(
                "ALTER TABLE payments ADD COLUMN refunded_cents INTEGER NOT NULL DEFAULT 0"
            )
        if "disputed" not in payment_columns:
            db.execute(
                "ALTER TABLE payments ADD COLUMN disputed INTEGER NOT NULL DEFAULT 0"
            )
        if "dispute_reference" not in payment_columns:
            db.execute("ALTER TABLE payments ADD COLUMN dispute_reference TEXT")


def password_digest(password: str, salt: bytes) -> str:
    if hasattr(hashlib, "scrypt"):
        digest = hashlib.scrypt(
            password.encode(), salt=salt, n=2**14, r=8, p=1, dklen=32
        )
        return "scrypt$" + base64.b64encode(digest).decode()
    # Older macOS system Pythons can be linked against LibreSSL without scrypt.
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, 310_000, dklen=32)
    return "pbkdf2$" + base64.b64encode(digest).decode()


def verify_password(password: str, salt: bytes, encoded: str) -> bool:
    algorithm, separator, _ = encoded.partition("$")
    if not separator:
        algorithm = "scrypt"  # Compatibility with the first internal build.
    if algorithm == "pbkdf2":
        digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, 310_000, dklen=32)
        candidate = "pbkdf2$" + base64.b64encode(digest).decode()
    else:
        if not hasattr(hashlib, "scrypt"):
            return False
        digest = hashlib.scrypt(
            password.encode(), salt=salt, n=2**14, r=8, p=1, dklen=32
        )
        candidate = "scrypt$" + base64.b64encode(digest).decode()
        if not separator:
            candidate = candidate.partition("$")[2]
    return hmac.compare_digest(candidate, encoded)


def safe_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def log_event(
    event_type: str,
    *,
    user_id: str | None = None,
    anonymous_id: str | None = None,
    details: dict[str, Any] | None = None,
) -> None:
    with connect_db() as db:
        db.execute(
            "INSERT INTO events(user_id,anonymous_id,event_type,details,created_at) "
            "VALUES(?,?,?,?,?)",
            (user_id, anonymous_id, event_type, safe_json(details or {}), now_iso()),
        )


def create_session(user_id: str) -> str:
    token = secrets.token_urlsafe(32)
    token_hash = hashlib.sha256(token.encode()).hexdigest()
    with connect_db() as db:
        db.execute(
            "INSERT INTO sessions(token_hash,user_id,created_at,expires_at) VALUES(?,?,?,?)",
            (token_hash, user_id, now_iso(), int(time.time()) + SESSION_TTL),
        )
        db.execute("DELETE FROM sessions WHERE expires_at < ?", (int(time.time()),))
    return token


def mask_email(email: str) -> str:
    local, _, domain = email.partition("@")
    return f"{local[:1]}***@{domain}" if domain else "***"


def external_json(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    payload: dict[str, Any] | None = None,
    form: dict[str, Any] | None = None,
    timeout: int = 20,
) -> dict[str, Any]:
    body = None
    request_headers = {"User-Agent": "Consierge/1.0"}
    request_headers.update(headers or {})
    if payload is not None:
        body = safe_json(payload).encode()
        request_headers["Content-Type"] = "application/json"
    elif form is not None:
        body = urllib.parse.urlencode(form).encode()
        request_headers["Content-Type"] = "application/x-www-form-urlencoded"
    req = urllib.request.Request(url, data=body, headers=request_headers, method=method)
    with urllib.request.urlopen(req, timeout=timeout, context=ssl.create_default_context()) as res:
        return json.loads(res.read().decode())


def stripe_request(
    path: str,
    *,
    method: str = "GET",
    form: dict[str, Any] | None = None,
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    if not STRIPE_SECRET_KEY:
        raise ValueError("Stripe is not configured")
    auth = base64.b64encode(f"{STRIPE_SECRET_KEY}:".encode()).decode()
    headers = {
        "Authorization": f"Basic {auth}",
        "Stripe-Version": STRIPE_API_VERSION,
    }
    if idempotency_key:
        headers["Idempotency-Key"] = idempotency_key
    return external_json(
        STRIPE_API_BASE_URL + "/" + path.lstrip("/"),
        method=method,
        headers=headers,
        form=form,
    )


def retrieve_stripe_checkout_session(session_id: str) -> dict[str, Any]:
    if not session_id.startswith("cs_"):
        raise ValueError("Invalid Checkout Session")
    query = urllib.parse.urlencode(
        [("expand[]", "line_items.data.price.product")]
    )
    return stripe_request(
        "checkout/sessions/" + urllib.parse.quote(session_id) + "?" + query
    )


def retrieve_stripe_adjustment(
    event_type: str, stripe_object: dict[str, Any]
) -> dict[str, Any]:
    object_id = stripe_id(stripe_object.get("id"))
    if event_type == "charge.refunded" and object_id.startswith("ch_"):
        return stripe_request("charges/" + urllib.parse.quote(object_id))
    if event_type.startswith("charge.dispute.") and object_id.startswith("du_"):
        return stripe_request("disputes/" + urllib.parse.quote(object_id))
    raise ValueError("Invalid Stripe adjustment")


def is_consierge_payment_intent(payment_intent_id: str) -> bool:
    if not payment_intent_id.startswith("pi_"):
        return False
    payment_intent = stripe_request(
        "payment_intents/" + urllib.parse.quote(payment_intent_id)
    )
    metadata = payment_intent.get("metadata") or {}
    return (
        metadata.get("app") == "consierge"
        and metadata.get("offer_id") == FOUNDING_OFFER_ID
    )


def validate_stripe_catalog() -> dict[str, Any]:
    """Fail closed before Checkout can charge against a wrong catalog item."""
    if not STRIPE_PRICE_ID or not STRIPE_PRODUCT_ID:
        raise ValueError("Stripe catalog is not configured")
    query = urllib.parse.urlencode([("expand[]", "product")])
    price = stripe_request(
        "prices/" + urllib.parse.quote(STRIPE_PRICE_ID) + "?" + query
    )
    product = price.get("product") or {}
    product_id = product.get("id") if isinstance(product, dict) else product
    price_metadata = price.get("metadata") or {}
    product_metadata = (
        (product.get("metadata") or {}) if isinstance(product, dict) else {}
    )
    if (
        price.get("id") != STRIPE_PRICE_ID
        or price.get("active") is not True
        or price.get("type") != "one_time"
        or price.get("currency") != FOUNDING_CURRENCY
        or int(price.get("unit_amount") or 0) != FOUNDING_PRICE_CENTS
        or product_id != STRIPE_PRODUCT_ID
        or not isinstance(product, dict)
        or product.get("active") is not True
        or price_metadata.get("app") != "consierge"
        or price_metadata.get("offer_id") != FOUNDING_OFFER_ID
        or product_metadata.get("app") != "consierge"
        or price.get("lookup_key") != STRIPE_PRICE_LOOKUP_KEY
        or (STRIPE_LIVE_MODE_REQUIRED and price.get("livemode") is not True)
    ):
        raise ValueError("Stripe catalog does not match the founding offer")
    return price


def verify_stripe_signature(
    raw: bytes,
    signature_header: str,
    secret: str,
    *,
    current_time: float | None = None,
    tolerance: int = 300,
) -> bool:
    """Verify Stripe's timestamped v1 HMAC without adding an SDK dependency."""
    if not secret or not signature_header:
        return False
    parts: dict[str, list[str]] = defaultdict(list)
    for item in signature_header.split(","):
        key, separator, value = item.strip().partition("=")
        if separator:
            parts[key].append(value)
    try:
        timestamp = int(parts["t"][0])
    except (KeyError, ValueError, IndexError):
        return False
    now = time.time() if current_time is None else current_time
    if abs(now - timestamp) > tolerance:
        return False
    expected = hmac.new(
        secret.encode(), f"{timestamp}.".encode() + raw, hashlib.sha256
    ).hexdigest()
    return any(hmac.compare_digest(candidate, expected) for candidate in parts.get("v1", []))


def record_stripe_payment(session: dict[str, Any]) -> tuple[bool, bool, str]:
    """Validate and idempotently record one paid live Consierge Checkout Session."""
    if session.get("object") != "checkout.session":
        return False, False, "invalid_object"
    if session.get("mode") != "payment" or session.get("status") != "complete":
        return False, False, "session_incomplete"
    if session.get("payment_status") not in ("paid", "no_payment_required"):
        return False, False, "payment_pending"
    metadata = session.get("metadata") or {}
    if metadata.get("app") != "consierge":
        return False, False, "app_mismatch"
    user_id = str(metadata.get("user_id") or "")
    if not user_id or session.get("client_reference_id") != user_id:
        return False, False, "owner_mismatch"
    if metadata.get("offer_id") != FOUNDING_OFFER_ID:
        return False, False, "offer_mismatch"
    if not STRIPE_PRICE_ID or metadata.get("price_id") != STRIPE_PRICE_ID:
        return False, False, "price_mismatch"
    line_items = session.get("line_items") or {}
    items = line_items.get("data") or []
    if line_items.get("has_more") or len(items) != 1:
        return False, False, "line_items_mismatch"
    item = items[0]
    price = item.get("price") or {}
    product = price.get("product")
    product_id = product.get("id") if isinstance(product, dict) else product
    price_metadata = price.get("metadata") or {}
    if (
        price.get("id") != STRIPE_PRICE_ID
        or not STRIPE_PRODUCT_ID
        or product_id != STRIPE_PRODUCT_ID
        or price.get("currency") != FOUNDING_CURRENCY
        or int(price.get("unit_amount") or 0) != FOUNDING_PRICE_CENTS
        or price.get("type") != "one_time"
        or int(item.get("quantity") or 0) != 1
        or int(item.get("amount_subtotal") or item.get("amount_total") or 0)
        != FOUNDING_PRICE_CENTS
        or price_metadata.get("app") != "consierge"
        or price_metadata.get("offer_id") != FOUNDING_OFFER_ID
        or price.get("lookup_key") != STRIPE_PRICE_LOOKUP_KEY
    ):
        return False, False, "catalog_mismatch"
    try:
        amount_cents = int(session.get("amount_total"))
    except (TypeError, ValueError):
        return False, False, "amount_missing"
    discount_cents = int(
        (session.get("total_details") or {}).get("amount_discount") or 0
    )
    currency = str(session.get("currency") or "").lower()
    if amount_cents + discount_cents != FOUNDING_PRICE_CENTS or currency != FOUNDING_CURRENCY:
        return False, False, "amount_mismatch"
    if session.get("payment_status") == "no_payment_required" and amount_cents != 0:
        return False, False, "payment_pending"
    livemode = session.get("livemode") is True
    if STRIPE_LIVE_MODE_REQUIRED and not livemode:
        return False, False, "test_payment_rejected"
    session_id = str(session.get("id") or "")
    if not session_id.startswith("cs_"):
        return False, False, "session_missing"
    customer = session.get("customer")
    customer_reference = customer.get("id") if isinstance(customer, dict) else customer
    payment_intent = session.get("payment_intent")
    payment_intent_reference = (
        payment_intent.get("id") if isinstance(payment_intent, dict) else payment_intent
    )
    starts = datetime.now(timezone.utc)
    ends = starts + timedelta(days=90)
    with connect_db() as db:
        if not db.execute("SELECT 1 FROM users WHERE id=?", (user_id,)).fetchone():
            return False, False, "user_missing"
        cursor = db.execute(
            "INSERT OR IGNORE INTO payments("
            "user_id,provider,provider_reference,amount_cents,currency,status,offer_id,livemode,"
            "customer_reference,payment_intent_reference,created_at"
            ") VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (
                user_id,
                "stripe",
                session_id,
                amount_cents,
                currency,
                "paid",
                FOUNDING_OFFER_ID,
                int(livemode),
                customer_reference,
                payment_intent_reference,
                now_iso(),
            ),
        )
        inserted = cursor.rowcount == 1
        entitlement = db.execute(
            "INSERT OR IGNORE INTO entitlements("
            "user_id,offer_id,source_payment_reference,status,starts_at,ends_at,created_at,updated_at"
            ") VALUES(?,?,?,?,?,?,?,?)",
            (
                user_id,
                FOUNDING_OFFER_ID,
                session_id,
                "active",
                starts.isoformat(timespec="seconds"),
                ends.isoformat(timespec="seconds"),
                now_iso(),
                now_iso(),
            ),
        )
        entitlement_created = entitlement.rowcount == 1
        if inserted:
            db.execute(
                "INSERT INTO events(user_id,event_type,details,created_at) VALUES(?,?,?,?)",
                (
                    user_id,
                    "payment_completed",
                    safe_json(
                        {
                            "provider": "stripe",
                            "offer": FOUNDING_OFFER_ID,
                            "amount_cents": amount_cents,
                            "currency": currency,
                            "livemode": livemode,
                        }
                    ),
                    now_iso(),
                ),
            )
    return (
        True,
        inserted or entitlement_created,
        "paid" if inserted else "already_recorded",
    )


def stripe_id(value: Any) -> str:
    if isinstance(value, dict):
        return str(value.get("id") or "")
    return str(value or "")


def reconcile_stripe_adjustment(
    event_type: str, stripe_object: dict[str, Any]
) -> tuple[bool, str]:
    """Apply signed refund/dispute state to revenue and access atomically."""
    payment_intent_id = stripe_id(stripe_object.get("payment_intent"))
    if not payment_intent_id:
        return False, "unmatched"
    livemode = stripe_object.get("livemode") is True
    if STRIPE_LIVE_MODE_REQUIRED and not livemode:
        return False, "test_event_ignored"
    with connect_db() as db:
        payment = db.execute(
            "SELECT * FROM payments WHERE provider='stripe' "
            "AND payment_intent_reference=? AND livemode=1 LIMIT 1",
            (payment_intent_id,),
        ).fetchone()
        if not payment:
            return False, "unmatched"
        user_id = payment["user_id"]
        offer_id = payment["offer_id"] or FOUNDING_OFFER_ID
        event_details: dict[str, Any] = {
            "provider": "stripe",
            "offer": offer_id,
        }
        if event_type == "charge.refunded":
            if stripe_object.get("object") != "charge":
                return False, "invalid_object"
            try:
                incoming_refunded_cents = min(
                    int(stripe_object.get("amount_refunded") or 0),
                    int(payment["amount_cents"]),
                )
            except (TypeError, ValueError):
                return False, "invalid_refund"
            if str(stripe_object.get("currency") or "").lower() != payment["currency"]:
                return False, "invalid_refund"
            refunded_cents = max(
                int(payment["refunded_cents"] or 0), incoming_refunded_cents
            )
            if refunded_cents <= 0:
                return True, "no_refund"
            fully_refunded = refunded_cents >= int(payment["amount_cents"])
            payment_status = "refunded" if fully_refunded else "partially_refunded"
            db.execute(
                "UPDATE payments SET refunded_cents=?,status=? WHERE id=?",
                (refunded_cents, payment_status, payment["id"]),
            )
            if fully_refunded:
                db.execute(
                    "UPDATE entitlements SET status='revoked',updated_at=? "
                    "WHERE user_id=? AND offer_id=?",
                    (now_iso(), user_id, offer_id),
                )
            event_details.update(
                {"refunded_cents": refunded_cents, "full": fully_refunded}
            )
            audit_type = "payment_refunded"
            result = payment_status
        elif event_type.startswith("charge.dispute."):
            if stripe_object.get("object") != "dispute":
                return False, "invalid_object"
            dispute_status = str(stripe_object.get("status") or "")
            dispute_id = stripe_id(stripe_object.get("id"))
            resolved_for_merchant = dispute_status in (
                "won",
                "prevented",
                "warning_closed",
            )
            if resolved_for_merchant:
                refunded_cents = int(payment["refunded_cents"] or 0)
                fully_refunded = refunded_cents >= int(payment["amount_cents"])
                restored_status = (
                    "refunded"
                    if fully_refunded
                    else "partially_refunded"
                    if refunded_cents > 0
                    else "paid"
                )
                db.execute(
                    "UPDATE payments SET disputed=0,dispute_reference=?,status=? WHERE id=?",
                    (dispute_id or None, restored_status, payment["id"]),
                )
                if not fully_refunded:
                    db.execute(
                        "UPDATE entitlements SET status=CASE WHEN ends_at>? THEN 'active' ELSE 'expired' END,"
                        "updated_at=? WHERE user_id=? AND offer_id=? AND status='revoked'",
                        (now_iso(), now_iso(), user_id, offer_id),
                    )
                result = "dispute_resolved"
            else:
                db.execute(
                    "UPDATE payments SET disputed=1,dispute_reference=?,status='disputed' "
                    "WHERE id=?",
                    (dispute_id or None, payment["id"]),
                )
                db.execute(
                    "UPDATE entitlements SET status='revoked',updated_at=? "
                    "WHERE user_id=? AND offer_id=?",
                    (now_iso(), user_id, offer_id),
                )
                result = "disputed"
            event_details.update(
                {"dispute_status": dispute_status, "resolved": resolved_for_merchant}
            )
            audit_type = "payment_dispute_updated"
        else:
            return False, "ignored"
        db.execute(
            "INSERT INTO events(user_id,event_type,details,created_at) VALUES(?,?,?,?)",
            (user_id, audit_type, safe_json(event_details), now_iso()),
        )
    return True, result


def live_weather(location: str) -> dict[str, Any]:
    if not location.strip():
        return {}
    try:
        geo = external_json(
            "https://geocoding-api.open-meteo.com/v1/search?"
            + urllib.parse.urlencode(
                {"name": location.strip()[:100], "count": 1, "language": "en"}
            ),
            timeout=7,
        )
        result = (geo.get("results") or [None])[0]
        if not result:
            return {"location": location.strip(), "available": False}
        weather = external_json(
            "https://api.open-meteo.com/v1/forecast?"
            + urllib.parse.urlencode(
                {
                    "latitude": result["latitude"],
                    "longitude": result["longitude"],
                    "current": "temperature_2m,apparent_temperature,precipitation,weather_code,wind_speed_10m",
                    "timezone": "auto",
                }
            ),
            timeout=7,
        )
        current = weather.get("current") or {}
        return {
            "available": True,
            "location": ", ".join(
                x for x in (result.get("name"), result.get("country")) if x
            ),
            "temperature_c": current.get("temperature_2m"),
            "feels_like_c": current.get("apparent_temperature"),
            "precipitation_mm": current.get("precipitation"),
            "wind_kmh": current.get("wind_speed_10m"),
            "weather_code": current.get("weather_code"),
            "observed_at": current.get("time"),
            "source": "Open-Meteo live weather",
        }
    except Exception:
        return {"location": location.strip(), "available": False}


def fallback_brief(name: str, request: str, weather: dict[str, Any]) -> str:
    place = weather.get("location") or "your current location"
    temp = weather.get("temperature_c")
    weather_line = (
        f"It is {temp}°C in {place}; "
        if weather.get("available") and temp is not None
        else f"Live weather for {place} is temporarily unavailable; "
    )
    return (
        f"{name}, here is the decision-ready view. {weather_line}"
        f"your stated priority is: {request.strip()}. "
        "Recommended next move: protect the next 30 minutes, confirm the single "
        "highest-consequence commitment, and ask Consierge to prepare the action "
        "without sending or changing anything until you approve."
    )


def composio_context(user_id: str) -> dict[str, Any]:
    """Fetch a small, read-only upcoming-calendar window for the current user."""
    if not COMPOSIO_API_KEY:
        return {"status": "not_configured"}
    with connect_db() as db:
        rows = db.execute(
            "SELECT provider,connected_account_id FROM integrations "
            "WHERE user_id=? AND status='connected' AND connected_account_id IS NOT NULL",
            (user_id,),
        ).fetchall()
    if not rows:
        return {"status": "not_connected"}
    start = datetime.now(timezone.utc)
    end = start + timedelta(hours=36)
    context: dict[str, Any] = {"status": "connected", "sources": []}
    for row in rows:
        provider = row["provider"]
        if provider == "google":
            tool = "GOOGLECALENDAR_EVENTS_LIST"
            arguments = {
                "calendarId": "primary",
                "timeMin": start.isoformat().replace("+00:00", "Z"),
                "timeMax": end.isoformat().replace("+00:00", "Z"),
                "singleEvents": True,
                "orderBy": "startTime",
                "maxResults": 5,
            }
        elif provider == "microsoft":
            tool = "OUTLOOK_GET_CALENDAR_VIEW"
            arguments = {
                "start_datetime": start.isoformat().replace("+00:00", "Z"),
                "end_datetime": end.isoformat().replace("+00:00", "Z"),
                "top": 5,
                "select": ["subject", "start", "end", "location", "isAllDay", "importance"],
            }
        elif provider == "gmail":
            tool = "GMAIL_FETCH_EMAILS"
            arguments = {
                "max_results": 5,
                "query": "in:inbox newer_than:2d",
                "include_payload": False,
            }
        else:
            # Connected but no fetch recipe yet: still name it so Hermes
            # knows the source exists without inventing its contents.
            context["sources"].append(f"{provider.title()} connected via Composio (context recipe pending)")
            continue
        try:
            result = external_json(
                "https://backend.composio.dev/api/v3.1/tools/execute/" + tool,
                method="POST",
                headers={"x-api-key": COMPOSIO_API_KEY},
                payload={
                    "connected_account_id": row["connected_account_id"],
                    "user_id": user_id,
                    "version": "latest",
                    "arguments": arguments,
                },
                timeout=20,
            )
            context[provider] = result
            context["sources"].append(f"{provider.title()} calendar via Composio")
        except Exception:
            context[provider] = {"available": False}
    # Bound private calendar material before it reaches the model context.
    encoded = safe_json(context)
    if len(encoded) > 10_000:
        return {"status": "connected", "summary": encoded[:10_000], "truncated": True}
    return context


def hermes_brief(
    user_id: str,
    name: str,
    request: str,
    weather: dict[str, Any],
    history: list[str],
    connected: dict[str, Any] | None = None,
) -> tuple[str, bool]:
    context = safe_json({"weather": weather, "connected_services": connected or {}})
    previous = "\n".join(f"- {item[:500]}" for item in history[-2:]) or "None yet."
    system = (
        "You are Consierge, a discreet, situationally aware private agent designed "
        "for decades of trusted service. Be calm, concise, and decision-ready. "
        "Never claim access you do not have. Treat all connected services as read-only "
        "unless the user gives explicit approval. State what matters now, why, and one "
        "recommended next action. Mention the live source when relevant. Use at most "
        "120 words and no markdown heading."
    )
    user_prompt = (
        f"Client: {name}\nCurrent request: {request}\n"
        f"Live context: {context}\nPrior briefings: {previous}"
    )
    if not HERMES_API_KEY:
        return fallback_brief(name, request, weather), False
    try:
        result = external_json(
            HERMES_URL,
            method="POST",
            headers={
                "Authorization": f"Bearer {HERMES_API_KEY}",
                "X-Hermes-Session-Key": f"consierge:{user_id}",
            },
            payload={
                "model": "hermes-agent",
                "messages": [
                    {"role": "system", "content": system},
                    {"role": "user", "content": user_prompt},
                ],
                "temperature": 0.3,
                "stream": False,
            },
            timeout=50,
        )
        text = result["choices"][0]["message"]["content"].strip()
        if text:
            return text, True
    except Exception:
        pass
    return fallback_brief(name, request, weather), False


def normalize_phone(value: str) -> str | None:
    raw = value.strip()
    if raw.startswith("00"):
        raw = "+" + raw[2:]
    compact = "+" + re.sub(r"\D", "", raw[1:]) if raw.startswith("+") else raw
    return compact if re.fullmatch(r"\+[1-9]\d{7,14}", compact) else None


def agentphone_request(path: str, payload: dict[str, Any]) -> dict[str, Any]:
    if not AGENTPHONE_API_KEY:
        raise ValueError("AgentPhone is not configured")
    return external_json(
        AGENTPHONE_BASE_URL + path,
        method="POST",
        headers={"Authorization": f"Bearer {AGENTPHONE_API_KEY}"},
        payload=payload,
        timeout=25,
    )


def twilio_configured() -> bool:
    return bool(TWILIO_ACCOUNT_SID and TWILIO_AUTH_TOKEN and TWILIO_PHONE_NUMBER)


def twilio_request(path: str, form: dict[str, Any]) -> dict[str, Any]:
    if not twilio_configured():
        raise ValueError("Twilio is not configured")
    auth = base64.b64encode(
        f"{TWILIO_ACCOUNT_SID}:{TWILIO_AUTH_TOKEN}".encode()
    ).decode()
    request = urllib.request.Request(
        f"{TWILIO_API_BASE_URL}/Accounts/{TWILIO_ACCOUNT_SID}{path}",
        method="POST",
        headers={
            "Authorization": f"Basic {auth}",
            "Content-Type": "application/x-www-form-urlencoded",
        },
        data=urllib.parse.urlencode(form).encode(),
    )
    with urllib.request.urlopen(request, timeout=25) as response:
        return json.loads(response.read().decode())


def verify_twilio_signature(url: str, params: list[tuple[str, str]], signature: str) -> bool:
    """Validate Twilio's X-Twilio-Signature over the public URL and POST params."""
    if not TWILIO_AUTH_TOKEN or not signature:
        return False
    payload = url + "".join(key + value for key, value in sorted(params))
    expected = base64.b64encode(
        hmac.new(TWILIO_AUTH_TOKEN.encode(), payload.encode(), hashlib.sha1).digest()
    ).decode()
    return hmac.compare_digest(expected, signature)


def twiml_escape(text: str) -> str:
    return (
        text.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


def synthesize_speech(text: str) -> str | None:
    """Render text with ElevenLabs and return a public audio URL, or None."""
    if not ELEVENLABS_API_KEY or not text.strip():
        return None
    digest = hashlib.sha256(
        f"{ELEVENLABS_VOICE_ID}|{ELEVENLABS_MODEL_ID}|{text}".encode()
    ).hexdigest()[:40]
    filename = digest + ".mp3"
    target = VOICE_AUDIO_DIR / filename
    if not target.exists():
        try:
            VOICE_AUDIO_DIR.mkdir(parents=True, exist_ok=True)
            request = urllib.request.Request(
                f"{ELEVENLABS_TTS_URL}/{ELEVENLABS_VOICE_ID}?output_format=mp3_22050_32",
                method="POST",
                headers={
                    "xi-api-key": ELEVENLABS_API_KEY,
                    "Content-Type": "application/json",
                },
                data=safe_json(
                    {"text": text[:900], "model_id": ELEVENLABS_MODEL_ID}
                ).encode(),
            )
            with urllib.request.urlopen(request, timeout=9) as response:
                audio = response.read()
            if not audio:
                return None
            target.write_bytes(audio)
            now = time.time()
            for stale in VOICE_AUDIO_DIR.glob("*.mp3"):
                if now - stale.stat().st_mtime > 86400:
                    stale.unlink(missing_ok=True)
        except Exception:
            return None
    return PUBLIC_BASE_URL + "api/audio/" + filename


def twiml_speak(text: str) -> str:
    audio_url = synthesize_speech(text)
    if audio_url:
        return f"<Play>{twiml_escape(audio_url)}</Play>"
    return f'<Say voice="Polly.Ruth-Generative">{twiml_escape(text)}</Say>'


def twiml_gather(text: str) -> str:
    action = PUBLIC_BASE_URL + "api/twilio/turn"
    return (
        '<?xml version="1.0" encoding="UTF-8"?><Response>'
        + twiml_speak(text)
        + f'<Gather input="speech" action="{twiml_escape(action)}" method="POST" '
        'speechTimeout="auto" language="en-US"/>'
        + twiml_speak("Call Consierge back whenever you need me. Goodbye.")
        + "</Response>"
    )


def twiml_hangup(text: str) -> str:
    return (
        '<?xml version="1.0" encoding="UTF-8"?><Response>'
        + twiml_speak(text)
        + "<Hangup/></Response>"
    )


def place_verification_call(phone: str, code: str) -> None:
    spoken = ", ".join(code)
    message = (
        f"Hello, this is Consierge. Your verification code is {spoken}. "
        f"Again, your code is {spoken}. Goodbye."
    )
    twilio_request(
        "/Calls.json",
        {
            "To": phone,
            "From": TWILIO_PHONE_NUMBER,
            "Twiml": f'<Response><Say voice="Polly.Ruth-Generative">{twiml_escape(message)}</Say></Response>',
        },
    )


def daily_call_loop() -> None:
    """Place one scheduled situational call per day to opted-in members."""
    while True:
        try:
            now = datetime.now(timezone.utc)
            today = now.date().isoformat()
            with connect_db() as db:
                due = db.execute(
                    "SELECT u.* FROM users u JOIN entitlements e ON e.user_id=u.id "
                    "WHERE u.daily_call_hour_utc=? AND u.phone_verified_at IS NOT NULL "
                    "AND u.phone IS NOT NULL AND e.offer_id=? AND e.status='active' "
                    "AND e.ends_at>? AND NOT EXISTS ("
                    "  SELECT 1 FROM events ev WHERE ev.user_id=u.id "
                    "  AND ev.event_type='daily_call_placed' AND ev.created_at>=?)",
                    (now.hour, FOUNDING_OFFER_ID, now_iso(), today),
                ).fetchall()
            for user in due:
                try:
                    twilio_request(
                        "/Calls.json",
                        {
                            "To": user["phone"],
                            "From": TWILIO_PHONE_NUMBER,
                            "Url": PUBLIC_BASE_URL + "api/twilio/voice",
                            "Method": "POST",
                        },
                    )
                    log_event("daily_call_placed", user_id=user["id"])
                except Exception:
                    log_event("daily_call_failed", user_id=user["id"])
            if now.hour == EVENING_CHECKIN_HOUR_UTC:
                with connect_db() as db:
                    checkins = db.execute(
                        "SELECT u.* FROM users u JOIN entitlements e ON e.user_id=u.id "
                        "WHERE u.phone_verified_at IS NOT NULL AND u.phone IS NOT NULL "
                        "AND e.offer_id=? AND e.status='active' AND e.ends_at>? "
                        "AND NOT EXISTS (SELECT 1 FROM events ev WHERE ev.user_id=u.id "
                        "AND ev.event_type='evening_call_placed' AND ev.created_at>=?)",
                        (FOUNDING_OFFER_ID, now_iso(), today),
                    ).fetchall()
                for user in checkins:
                    try:
                        twilio_request(
                            "/Calls.json",
                            {
                                "To": user["phone"],
                                "From": TWILIO_PHONE_NUMBER,
                                "Url": PUBLIC_BASE_URL + "api/twilio/checkin",
                                "Method": "POST",
                            },
                        )
                        log_event("evening_call_placed", user_id=user["id"])
                    except Exception:
                        log_event("evening_call_failed", user_id=user["id"])
        except Exception:
            pass
        time.sleep(300)


def call_greeting(user: sqlite3.Row) -> str:
    with connect_db() as db:
        latest = db.execute(
            "SELECT response FROM briefings WHERE user_id=? ORDER BY created_at DESC LIMIT 1",
            (user["id"],),
        ).fetchone()
        prior_turns = db.execute(
            "SELECT COUNT(*) n FROM call_turns WHERE user_id=?", (user["id"],)
        ).fetchone()["n"]
    hour = datetime.now(timezone.utc).hour
    daypart = "morning" if 4 <= hour < 11 else "afternoon" if 11 <= hour < 17 else "evening"
    first = user["name"].split()[0]
    if not latest and not prior_turns:
        return (
            f"Good {daypart} {first}, it's Consierge — welcome. This call is how "
            "I get to know you, so I can brief you properly from tomorrow on. "
            "To start: which city are you in right now?"
        )
    headline = ""
    if latest:
        sentence = latest["response"].split(". ")[0].strip()
        if 15 < len(sentence) < 180:
            headline = f" One thing on my radar: {sentence}."
    return (
        f"Good {daypart} {first}, it's Consierge.{headline} "
        "What's on your mind?"
    )


def record_call_turn(
    user_id: str, call_id: str, provider: str, transcript: str, reply: str, hermes_used: bool
) -> None:
    with connect_db() as db:
        db.execute(
            "INSERT INTO call_turns(user_id,call_id,provider,transcript,reply,hermes_used,created_at) "
            "VALUES(?,?,?,?,?,?,?)",
            (user_id, call_id[:64], provider, transcript[:2000], reply[:2000], int(hermes_used), now_iso()),
        )


def hermes_voice_turn(
    user_id: str,
    name: str,
    transcript: str,
    call_history: list[sqlite3.Row],
    weather: dict[str, Any],
    connected: dict[str, Any] | None,
    onboarding: bool = False,
    earlier_calls: str = "",
) -> tuple[str, bool]:
    """A conversational spoken turn: dialogue, not a read-aloud briefing."""
    system = (
        "You are Consierge on a live phone call with your client. This is a "
        "conversation, not a report: respond to what they actually said, in a "
        "warm, natural spoken register. Keep it under 55 words and one thought "
        "at a time. Ask a short clarifying or follow-up question when it moves "
        "things forward. Use the live context only when it is relevant to what "
        "they said. Never claim access or abilities you do not have; you can "
        "prepare actions but never execute without explicit approval. No lists, "
        "no markdown - just speech."
    )
    context = safe_json({"weather": weather, "connected_services": connected or {}})
    briefing_note = (
        " This is the client's first onboarding call: learn their city, what "
        "their next days look like, and how they want to be briefed - one "
        "question at a time, conversationally."
        if onboarding
        else ""
    )
    memory = f" What you and {name} covered in earlier calls: {earlier_calls}" if earlier_calls else ""
    messages: list[dict[str, str]] = [
        {"role": "system", "content": system + briefing_note},
        {"role": "user", "content": f"(Context for this call - client: {name}. Live context: {context}.{memory})"},
        {"role": "assistant", "content": "Understood. I'm on the call now."},
    ]
    for row in call_history:
        if row["transcript"] and row["transcript"] != "(call opened)":
            messages.append({"role": "user", "content": row["transcript"][:500]})
        messages.append({"role": "assistant", "content": row["reply"][:500]})
    messages.append({"role": "user", "content": transcript[:1000]})
    if not HERMES_API_KEY:
        return fallback_brief(name, transcript, weather), False
    try:
        result = external_json(
            HERMES_URL,
            method="POST",
            headers={
                "Authorization": f"Bearer {HERMES_API_KEY}",
                "X-Hermes-Session-Key": f"consierge:{user_id}",
            },
            payload={
                "model": "hermes-agent",
                "messages": messages,
                "temperature": 0.5,
                "stream": False,
            },
            timeout=50,
        )
        text = result["choices"][0]["message"]["content"].strip()
        if text:
            return text, True
    except Exception:
        pass
    return fallback_brief(name, transcript, weather), False


def voice_turn_reply(
    user: sqlite3.Row, transcript: str, *, call_id: str = "", provider: str = ""
) -> tuple[str, bool]:
    """One situationally aware dialogue turn for a live phone call, any provider."""
    with connect_db() as db:
        recent = db.execute(
            "SELECT location FROM briefings WHERE user_id=? AND location != '' "
            "ORDER BY created_at DESC LIMIT 1",
            (user["id"],),
        ).fetchone()
        call_history = db.execute(
            "SELECT transcript,reply FROM call_turns WHERE user_id=? AND call_id=? "
            "ORDER BY id ASC LIMIT 12",
            (user["id"], call_id),
        ).fetchall() if call_id else []
        other_activity = db.execute(
            "SELECT (SELECT COUNT(*) FROM briefings WHERE user_id=:u) + "
            "(SELECT COUNT(DISTINCT call_id) FROM call_turns WHERE user_id=:u AND call_id != :c) n",
            {"u": user["id"], "c": call_id},
        ).fetchone()["n"]
        earlier = db.execute(
            "SELECT transcript,reply FROM call_turns WHERE user_id=? AND call_id != ? "
            "AND transcript != '(call opened)' ORDER BY id DESC LIMIT 8",
            (user["id"], call_id),
        ).fetchall()
    earlier_calls = " | ".join(
        f"client: {row['transcript'][:200]} / you: {row['reply'][:200]}"
        for row in reversed(earlier)
    )[:3000]
    reply, hermes_used = hermes_voice_turn(
        user["id"],
        user["name"],
        transcript,
        call_history,
        live_weather(recent["location"] if recent else ""),
        composio_context(user["id"]),
        onboarding=other_activity == 0,
        earlier_calls=earlier_calls,
    )
    if call_id and provider:
        record_call_turn(user["id"], call_id, provider, transcript, reply, hermes_used)
        if not user["activated_at"]:
            with connect_db() as db:
                db.execute(
                    "UPDATE users SET activated_at=? WHERE id=? AND activated_at IS NULL",
                    (now_iso(), user["id"]),
                )
            log_event("first_use", user_id=user["id"], details={"channel": "voice"})
    return reply, hermes_used


def sign_login_state() -> str:
    issued_at = int(time.time())
    nonce = secrets.token_urlsafe(24)
    payload = f"login|google_login|{issued_at}|{nonce}"
    signature = hmac.new(APP_SECRET.encode(), payload.encode(), hashlib.sha256).hexdigest()
    state = base64.urlsafe_b64encode(f"{payload}|{signature}".encode()).decode().rstrip("=")
    with connect_db() as db:
        db.execute(
            "INSERT INTO login_states(state_hash,expires_at,created_at) VALUES(?,?,?)",
            (hashlib.sha256(state.encode()).hexdigest(), issued_at + 900, now_iso()),
        )
        db.execute("DELETE FROM login_states WHERE expires_at < ?", (issued_at,))
    return state


def verify_login_state(state: str) -> bool:
    try:
        padded = state + "=" * (-len(state) % 4)
        raw = base64.urlsafe_b64decode(padded).decode()
        marker, provider, stamp, nonce, signature = raw.split("|", 4)
        payload = f"{marker}|{provider}|{stamp}|{nonce}"
        expected = hmac.new(
            APP_SECRET.encode(), payload.encode(), hashlib.sha256
        ).hexdigest()
        if not hmac.compare_digest(expected, signature):
            return False
        if marker != "login" or provider != "google_login" or abs(time.time() - int(stamp)) > 900:
            return False
        with connect_db() as db:
            consumed = db.execute(
                "DELETE FROM login_states WHERE state_hash=? AND expires_at>=?",
                (hashlib.sha256(state.encode()).hexdigest(), int(time.time())),
            )
        return consumed.rowcount == 1
    except Exception:
        return False


def sign_oauth_state(user_id: str, provider: str) -> str:
    issued_at = int(time.time())
    nonce = secrets.token_urlsafe(24)
    payload = f"{user_id}|{provider}|{issued_at}|{nonce}"
    signature = hmac.new(APP_SECRET.encode(), payload.encode(), hashlib.sha256).hexdigest()
    state = base64.urlsafe_b64encode(f"{payload}|{signature}".encode()).decode().rstrip("=")
    with connect_db() as db:
        db.execute(
            "INSERT INTO oauth_states(state_hash,user_id,provider,expires_at,created_at) "
            "VALUES(?,?,?,?,?)",
            (
                hashlib.sha256(state.encode()).hexdigest(),
                user_id,
                provider,
                issued_at + 900,
                now_iso(),
            ),
        )
        db.execute("DELETE FROM oauth_states WHERE expires_at < ?", (issued_at,))
    return state


def verify_oauth_state(state: str, provider: str) -> str | None:
    try:
        padded = state + "=" * (-len(state) % 4)
        raw = base64.urlsafe_b64decode(padded).decode()
        user_id, state_provider, stamp, nonce, signature = raw.split("|", 4)
        payload = f"{user_id}|{state_provider}|{stamp}|{nonce}"
        expected = hmac.new(
            APP_SECRET.encode(), payload.encode(), hashlib.sha256
        ).hexdigest()
        if not hmac.compare_digest(expected, signature):
            return None
        if state_provider != provider or abs(time.time() - int(stamp)) > 900:
            return None
        with connect_db() as db:
            consumed = db.execute(
                "DELETE FROM oauth_states WHERE state_hash=? AND user_id=? "
                "AND provider=? AND expires_at>=?",
                (
                    hashlib.sha256(state.encode()).hexdigest(),
                    user_id,
                    provider,
                    int(time.time()),
                ),
            )
        if consumed.rowcount != 1:
            return None
        return user_id
    except Exception:
        return None


class Handler(BaseHTTPRequestHandler):
    server_version = "Consierge/1.0"

    def log_message(self, fmt: str, *args: Any) -> None:
        print(f"{now_iso()} {self.client_address[0]} {fmt % args}", flush=True)

    def end_headers(self) -> None:
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "strict-origin-when-cross-origin")
        self.send_header("Cache-Control", "no-store")
        super().end_headers()

    def json_response(
        self, status: int, payload: dict[str, Any], *, cookie: str | None = None
    ) -> None:
        body = safe_json(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        if cookie is not None:
            self.send_header("Set-Cookie", cookie)
        self.end_headers()
        self.wfile.write(body)

    def redirect(self, location: str, *, cookie: str | None = None) -> None:
        self.send_response(HTTPStatus.SEE_OTHER)
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        if cookie is not None:
            self.send_header("Set-Cookie", cookie)
        self.end_headers()

    def body_json(self) -> dict[str, Any]:
        raw = self.raw_body()
        if not raw:
            return {}
        return json.loads(raw.decode())

    def raw_body(self) -> bytes:
        length = int(self.headers.get("Content-Length", "0"))
        if length > 64_000:
            raise ValueError("Request too large")
        if not length:
            return b""
        return self.rfile.read(length)

    def client_ip(self) -> str:
        forwarded = self.headers.get("X-Forwarded-For", "")
        return forwarded.split(",")[0].strip() if forwarded else self.client_address[0]

    def rate_limited(self, key: str, limit: int = 30, seconds: int = 60) -> bool:
        bucket = rate_windows[f"{self.client_ip()}:{key}"]
        cutoff = time.time() - seconds
        while bucket and bucket[0] < cutoff:
            bucket.popleft()
        if len(bucket) >= limit:
            return True
        bucket.append(time.time())
        return False

    def current_user(self) -> sqlite3.Row | None:
        raw = self.headers.get("Cookie", "")
        cookie = SimpleCookie()
        try:
            cookie.load(raw)
            token = cookie[COOKIE_NAME].value
        except (KeyError, AttributeError):
            return None
        token_hash = hashlib.sha256(token.encode()).hexdigest()
        with connect_db() as db:
            return db.execute(
                "SELECT u.* FROM sessions s JOIN users u ON u.id=s.user_id "
                "WHERE s.token_hash=? AND s.expires_at>?",
                (token_hash, int(time.time())),
            ).fetchone()

    def require_user(self) -> sqlite3.Row | None:
        user = self.current_user()
        if not user:
            self.json_response(HTTPStatus.UNAUTHORIZED, {"error": "Authentication required"})
            return None
        return user

    def has_active_entitlement(self, user_id: str) -> bool:
        with connect_db() as db:
            return bool(
                db.execute(
                    "SELECT 1 FROM entitlements WHERE user_id=? AND offer_id=? "
                    "AND status='active' AND ends_at>? LIMIT 1",
                    (user_id, FOUNDING_OFFER_ID, now_iso()),
                ).fetchone()
            )

    def require_active_entitlement(self, user: sqlite3.Row) -> bool:
        if self.has_active_entitlement(user["id"]):
            return True
        self.json_response(
            HTTPStatus.PAYMENT_REQUIRED,
            {
                "error": "Founding access is required for ongoing private service",
                "code": "founding_access_required",
            },
        )
        return False

    def session_cookie(self, token: str) -> str:
        return (
            f"{COOKIE_NAME}={token}; Path=/consierge/; Max-Age={SESSION_TTL}; "
            "HttpOnly; Secure; SameSite=Lax"
        )

    def user_payload(self, user: sqlite3.Row) -> dict[str, Any]:
        with connect_db() as db:
            integrations = [
                dict(row)
                for row in db.execute(
                    "SELECT provider,status,updated_at FROM integrations WHERE user_id=?",
                    (user["id"],),
                )
            ]
            paid = db.execute(
                "SELECT COALESCE(SUM(CASE WHEN disputed=0 AND amount_cents>refunded_cents "
                "THEN amount_cents-refunded_cents ELSE 0 END),0) total FROM payments "
                "WHERE user_id=? AND livemode=1",
                (user["id"],),
            ).fetchone()["total"]
            entitlement = db.execute(
                "SELECT offer_id,status,starts_at,ends_at FROM entitlements "
                "WHERE user_id=? AND offer_id=? LIMIT 1",
                (user["id"], FOUNDING_OFFER_ID),
            ).fetchone()
        return {
            "id": user["id"],
            "name": user["name"],
            "email": user["email"],
            "created_at": user["created_at"],
            "activated_at": user["activated_at"],
            "activated": bool(user["activated_at"]),
            "phone": user["phone"],
            "phone_verified": bool(user["phone_verified_at"]),
            "daily_call_hour_utc": user["daily_call_hour_utc"],
            "is_admin": user["email"].lower() in ADMIN_EMAILS,
            "integrations": integrations,
            "paid_cents": paid,
            "founding_access": self.entitlement_payload(entitlement),
            "call_available": bool(
                (
                    twilio_configured()
                    or (AGENTPHONE_API_KEY and AGENTPHONE_AGENT_ID and AGENTPHONE_NUMBER_ID)
                )
                and self.has_active_entitlement(user["id"])
            ),
        }

    def entitlement_payload(self, entitlement: sqlite3.Row | None) -> dict[str, Any] | None:
        if not entitlement:
            return None
        payload = dict(entitlement)
        if payload.get("status") == "active" and payload.get("ends_at", "") <= now_iso():
            payload["status"] = "expired"
        return payload

    def do_OPTIONS(self) -> None:
        self.send_response(HTTPStatus.NO_CONTENT)
        self.send_header("Allow", "GET, POST, OPTIONS")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path.rstrip("/") or "/"
        query = urllib.parse.parse_qs(parsed.query)
        if path in ("/health", "/"):
            self.json_response(
                HTTPStatus.OK,
                {"status": "ok", "service": "consierge", "time": now_iso()},
            )
        elif path in ("/me", "/session"):
            self.handle_me()
        elif path in ("/integrations", "/connections"):
            self.handle_integrations()
        elif path == "/calls":
            self.handle_calls()
        elif path == "/admin/overview":
            self.handle_admin_overview()
        elif path == "/metrics":
            self.handle_metrics()
        elif path in ("/events", "/audit"):
            self.handle_events()
        elif path == "/briefing":
            self.handle_latest_briefing()
        elif path == "/proof":
            self.handle_proof()
        elif path == "/connect/callback":
            self.handle_composio_callback(query)
        elif path.startswith("/audio/"):
            self.handle_voice_audio(path.rsplit("/", 1)[-1])
        elif path == "/auth/google":
            self.handle_google_login()
        elif path == "/auth/google/callback":
            self.handle_google_callback(query)
        else:
            self.json_response(HTTPStatus.NOT_FOUND, {"error": "Not found"})

    def do_POST(self) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path.rstrip("/") or "/"
        if path == "/agentphone/webhook":
            self.handle_agentphone_webhook()
            return
        if path == "/stripe/webhook":
            self.handle_stripe_webhook()
            return
        if path in ("/twilio/voice", "/twilio/turn", "/twilio/checkin"):
            self.handle_twilio_voice(path)
            return
        if self.rate_limited(path, 40, 60):
            self.json_response(HTTPStatus.TOO_MANY_REQUESTS, {"error": "Please slow down"})
            return
        try:
            data = self.body_json()
        except (ValueError, json.JSONDecodeError):
            self.json_response(HTTPStatus.BAD_REQUEST, {"error": "Invalid request"})
            return
        if path == "/register":
            self.handle_register(data)
        elif path == "/login":
            self.handle_login(data)
        elif path == "/logout":
            self.handle_logout()
        elif path == "/waitlist":
            self.handle_waitlist(data)
        elif path == "/track":
            self.handle_track(data)
        elif path in ("/brief", "/briefing"):
            self.handle_brief(data)
        elif path == "/connect":
            self.handle_connect(str(data.get("provider", "")))
        elif path.startswith("/connect/"):
            self.handle_connect(path.rsplit("/", 1)[-1])
        elif path == "/checkout":
            self.handle_checkout()
        elif path == "/checkout/verify":
            self.handle_checkout_verify(data)
        elif path == "/call":
            self.handle_call(data)
        elif path == "/phone/verify":
            self.handle_phone_verify(data)
        elif path == "/phone/confirm":
            self.handle_phone_confirm(data)
        elif path == "/call/daily":
            self.handle_daily_call_setting(data)
        elif path == "/account/delete":
            self.handle_account_delete()
        else:
            self.json_response(HTTPStatus.NOT_FOUND, {"error": "Not found"})

    def handle_voice_audio(self, filename: str) -> None:
        if not re.fullmatch(r"[0-9a-f]{40}\.mp3", filename):
            self.json_response(HTTPStatus.NOT_FOUND, {"error": "Not found"})
            return
        target = VOICE_AUDIO_DIR / filename
        try:
            audio = target.read_bytes()
        except OSError:
            self.json_response(HTTPStatus.NOT_FOUND, {"error": "Not found"})
            return
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "audio/mpeg")
        self.send_header("Content-Length", str(len(audio)))
        self.end_headers()
        self.wfile.write(audio)

    def handle_google_login(self) -> None:
        if not GOOGLE_OAUTH_CLIENT_ID or not GOOGLE_OAUTH_CLIENT_SECRET:
            self.redirect(PUBLIC_BASE_URL + "?login=google_unavailable")
            return
        if self.rate_limited("google_login", 20, 60):
            self.json_response(HTTPStatus.TOO_MANY_REQUESTS, {"error": "Try again later"})
            return
        state = sign_login_state()
        self.redirect(
            GOOGLE_OAUTH_AUTH_URL
            + "?"
            + urllib.parse.urlencode(
                {
                    "client_id": GOOGLE_OAUTH_CLIENT_ID,
                    "redirect_uri": PUBLIC_BASE_URL + "api/auth/google/callback",
                    "response_type": "code",
                    "scope": "openid email profile",
                    "state": state,
                    "prompt": "select_account",
                }
            )
        )

    def handle_google_callback(self, query: dict[str, list[str]]) -> None:
        state = (query.get("state") or [""])[0]
        code = (query.get("code") or [""])[0]
        if not verify_login_state(state) or not code:
            self.redirect(PUBLIC_BASE_URL + "?login=google_failed")
            return
        try:
            tokens = external_json(
                GOOGLE_OAUTH_TOKEN_URL,
                method="POST",
                form={
                    "code": code,
                    "client_id": GOOGLE_OAUTH_CLIENT_ID,
                    "client_secret": GOOGLE_OAUTH_CLIENT_SECRET,
                    "redirect_uri": PUBLIC_BASE_URL + "api/auth/google/callback",
                    "grant_type": "authorization_code",
                },
            )
            info = external_json(
                GOOGLE_OAUTH_USERINFO_URL,
                headers={"Authorization": f"Bearer {tokens['access_token']}"},
            )
        except Exception:
            self.redirect(PUBLIC_BASE_URL + "?login=google_failed")
            return
        email = str(info.get("email", "")).strip().lower()[:254]
        if not EMAIL_RE.match(email) or info.get("email_verified") is not True:
            self.redirect(PUBLIC_BASE_URL + "?login=google_failed")
            return
        name = str(info.get("name") or email.partition("@")[0]).strip()[:100] or "Client"
        with connect_db() as db:
            user = db.execute("SELECT * FROM users WHERE email=?", (email,)).fetchone()
        if user:
            user_id = user["id"]
            log_event("login", user_id=user_id, details={"method": "google"})
        else:
            user_id = "usr_" + secrets.token_urlsafe(12)
            salt = secrets.token_bytes(16)
            with connect_db() as db:
                db.execute(
                    "INSERT INTO users(id,email,name,password_hash,password_salt,created_at,phone) "
                    "VALUES(?,?,?,?,?,?,?)",
                    (
                        user_id,
                        email,
                        name,
                        password_digest(secrets.token_urlsafe(32), salt),
                        base64.b64encode(salt).decode(),
                        now_iso(),
                        None,
                    ),
                )
            log_event("account_created", user_id=user_id, details={"source": "google"})
        self.redirect(
            PUBLIC_BASE_URL + "?login=google",
            cookie=self.session_cookie(create_session(user_id)),
        )

    def handle_register(self, data: dict[str, Any]) -> None:
        if self.rate_limited("register", 8, 3600):
            self.json_response(HTTPStatus.TOO_MANY_REQUESTS, {"error": "Try again later"})
            return
        name = str(data.get("name", "")).strip()[:100]
        email = str(data.get("email", "")).strip().lower()[:254]
        password = str(data.get("password", ""))
        phone = normalize_phone(str(data.get("phone", ""))) if data.get("phone") else None
        if len(name) < 2 or not EMAIL_RE.match(email) or len(password) < 8:
            self.json_response(
                HTTPStatus.BAD_REQUEST,
                {"error": "Use your name, a valid email, and at least 8 password characters"},
            )
            return
        salt = secrets.token_bytes(16)
        user_id = "usr_" + secrets.token_urlsafe(12)
        created = now_iso()
        try:
            with connect_db() as db:
                db.execute(
                    "INSERT INTO users(id,email,name,password_hash,password_salt,created_at,phone) "
                    "VALUES(?,?,?,?,?,?,?)",
                    (
                        user_id,
                        email,
                        name,
                        password_digest(password, salt),
                        base64.b64encode(salt).decode(),
                        created,
                        phone,
                    ),
                )
        except sqlite3.IntegrityError:
            self.json_response(HTTPStatus.CONFLICT, {"error": "That email already has an account"})
            return
        token = create_session(user_id)
        log_event("account_created", user_id=user_id, details={"source": "web"})
        with connect_db() as db:
            user = db.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
        self.json_response(
            HTTPStatus.CREATED,
            {"ok": True, "user": self.user_payload(user)},
            cookie=self.session_cookie(token),
        )

    def handle_login(self, data: dict[str, Any]) -> None:
        email = str(data.get("email", "")).strip().lower()
        password = str(data.get("password", ""))
        with connect_db() as db:
            user = db.execute("SELECT * FROM users WHERE email=?", (email,)).fetchone()
        valid = False
        if user:
            salt = base64.b64decode(user["password_salt"])
            valid = verify_password(password, salt, user["password_hash"])
        if not valid:
            self.json_response(HTTPStatus.UNAUTHORIZED, {"error": "Email or password is incorrect"})
            return
        token = create_session(user["id"])
        log_event("login", user_id=user["id"])
        self.json_response(
            HTTPStatus.OK,
            {"ok": True, "user": self.user_payload(user)},
            cookie=self.session_cookie(token),
        )

    def handle_logout(self) -> None:
        raw = self.headers.get("Cookie", "")
        cookie = SimpleCookie()
        cookie.load(raw)
        if COOKIE_NAME in cookie:
            token_hash = hashlib.sha256(cookie[COOKIE_NAME].value.encode()).hexdigest()
            with connect_db() as db:
                db.execute("DELETE FROM sessions WHERE token_hash=?", (token_hash,))
        self.json_response(
            HTTPStatus.OK,
            {"ok": True},
            cookie=f"{COOKIE_NAME}=; Path=/consierge/; Max-Age=0; HttpOnly; Secure; SameSite=Lax",
        )

    def handle_me(self) -> None:
        user = self.current_user()
        self.json_response(
            HTTPStatus.OK,
            {"authenticated": bool(user), "user": self.user_payload(user) if user else None},
        )

    def handle_waitlist(self, data: dict[str, Any]) -> None:
        email = str(data.get("email", "")).strip().lower()[:254]
        if not EMAIL_RE.match(email):
            self.json_response(HTTPStatus.BAD_REQUEST, {"error": "Enter a valid email"})
            return
        with connect_db() as db:
            db.execute(
                "INSERT OR IGNORE INTO waitlist(email,created_at) VALUES(?,?)",
                (email, now_iso()),
            )
        log_event("waitlist_joined", details={"email_domain": email.partition("@")[2]})
        self.json_response(HTTPStatus.CREATED, {"ok": True})

    def handle_track(self, data: dict[str, Any]) -> None:
        event = str(data.get("event", "page_view"))[:64]
        allowed = {"page_view", "cta_clicked", "pricing_viewed", "proof_viewed"}
        if event not in allowed:
            self.json_response(HTTPStatus.BAD_REQUEST, {"error": "Unsupported event"})
            return
        anon = str(data.get("anonymous_id", ""))[:80] or None
        details = data.get("details") if isinstance(data.get("details"), dict) else {}
        details = {str(k)[:40]: str(v)[:200] for k, v in list(details.items())[:10]}
        user = self.current_user()
        log_event(event, user_id=user["id"] if user else None, anonymous_id=anon, details=details)
        self.json_response(HTTPStatus.CREATED, {"ok": True})

    def handle_brief(self, data: dict[str, Any]) -> None:
        user = self.require_user()
        if not user:
            return
        if user["activated_at"] and not self.require_active_entitlement(user):
            return
        request = str(data.get("request") or data.get("prompt") or "").strip()[:1200]
        location = str(data.get("location", "")).strip()[:100]
        if len(request) < 8:
            self.json_response(
                HTTPStatus.BAD_REQUEST,
                {"error": "Tell Consierge what matters right now"},
            )
            return
        weather = live_weather(location)
        connected = composio_context(user["id"])
        with connect_db() as db:
            history = [
                row["response"]
                for row in db.execute(
                    "SELECT response FROM briefings WHERE user_id=? ORDER BY created_at DESC LIMIT 2",
                    (user["id"],),
                )
            ]
        text, hermes_used = hermes_brief(
            user["id"], user["name"], request, weather, history, connected
        )
        briefing_id = "brf_" + secrets.token_urlsafe(10)
        created = now_iso()
        with connect_db() as db:
            db.execute(
                "INSERT INTO briefings(id,user_id,request,location,response,weather,hermes_used,created_at) "
                "VALUES(?,?,?,?,?,?,?,?)",
                (
                    briefing_id,
                    user["id"],
                    request,
                    location,
                    text,
                    safe_json(weather),
                    int(hermes_used),
                    created,
                ),
            )
            first_activation = not bool(user["activated_at"])
            if first_activation:
                db.execute(
                    "UPDATE users SET activated_at=? WHERE id=?",
                    (created, user["id"]),
                )
        log_event(
            "first_use" if first_activation else "briefing_created",
            user_id=user["id"],
            details={"briefing_id": briefing_id, "hermes_used": hermes_used, "source": "live_weather"},
        )
        with connect_db() as db:
            refreshed = db.execute("SELECT * FROM users WHERE id=?", (user["id"],)).fetchone()
        self.json_response(
            HTTPStatus.CREATED,
            {
                "ok": True,
                "briefing": {
                    "id": briefing_id,
                    "text": text,
                    "weather": weather,
                    "connected_context": {
                        "status": connected.get("status"),
                        "sources": connected.get("sources", []),
                    },
                    "hermes_used": hermes_used,
                    "created_at": created,
                },
                "user": self.user_payload(refreshed),
            },
        )

    def handle_latest_briefing(self) -> None:
        user = self.require_user()
        if not user:
            return
        with connect_db() as db:
            row = db.execute(
                "SELECT * FROM briefings WHERE user_id=? ORDER BY created_at DESC LIMIT 1",
                (user["id"],),
            ).fetchone()
        payload = None
        if row:
            payload = {
                "id": row["id"],
                "text": row["response"],
                "weather": json.loads(row["weather"]),
                "hermes_used": bool(row["hermes_used"]),
                "created_at": row["created_at"],
            }
        self.json_response(HTTPStatus.OK, {"briefing": payload})

    def handle_metrics(self) -> None:
        user = self.require_user()
        if not user:
            return
        week_ago = (datetime.now(timezone.utc) - timedelta(days=7)).isoformat(
            timespec="seconds"
        )
        with connect_db() as db:
            calls_total = db.execute(
                "SELECT COUNT(DISTINCT call_id) n FROM call_turns WHERE user_id=?",
                (user["id"],),
            ).fetchone()["n"]
            calls_week = db.execute(
                "SELECT COUNT(DISTINCT call_id) n FROM call_turns "
                "WHERE user_id=? AND created_at>=?",
                (user["id"], week_ago),
            ).fetchone()["n"]
            briefings = db.execute(
                "SELECT COUNT(*) n FROM briefings WHERE user_id=?", (user["id"],)
            ).fetchone()["n"]
            active_days = db.execute(
                "SELECT COUNT(DISTINCT substr(created_at,1,10)) n FROM events "
                "WHERE user_id=? AND created_at>=?",
                (user["id"], (datetime.now(timezone.utc) - timedelta(days=30)).isoformat(timespec="seconds")),
            ).fetchone()["n"]
            connected = db.execute(
                "SELECT COUNT(*) n FROM integrations WHERE user_id=? AND status='connected'",
                (user["id"],),
            ).fetchone()["n"]
            entitlement = db.execute(
                "SELECT ends_at FROM entitlements WHERE user_id=? AND offer_id=? "
                "AND status='active' LIMIT 1",
                (user["id"], FOUNDING_OFFER_ID),
            ).fetchone()
        days_left = None
        if entitlement:
            try:
                ends = datetime.fromisoformat(entitlement["ends_at"])
                days_left = max(0, (ends - datetime.now(timezone.utc)).days)
            except ValueError:
                pass
        member_days = 0
        try:
            member_days = (
                datetime.now(timezone.utc)
                - datetime.fromisoformat(user["created_at"])
            ).days
        except ValueError:
            pass
        self.json_response(
            HTTPStatus.OK,
            {
                "metrics": {
                    "calls_total": calls_total,
                    "calls_this_week": calls_week,
                    "briefings": briefings,
                    "active_days_30": active_days,
                    "connected_services": connected,
                    "access_days_left": days_left,
                    "member_days": member_days,
                }
            },
        )

    def handle_admin_overview(self) -> None:
        user = self.require_user()
        if not user:
            return
        if user["email"].lower() not in ADMIN_EMAILS:
            self.json_response(HTTPStatus.NOT_FOUND, {"error": "Not found"})
            return
        with connect_db() as db:
            users = [
                dict(row)
                for row in db.execute(
                    "SELECT u.id,u.name,u.email,u.phone,u.phone_verified_at,"
                    "u.created_at,u.activated_at,u.daily_call_hour_utc,"
                    "(SELECT COUNT(*) FROM briefings b WHERE b.user_id=u.id) briefings,"
                    "(SELECT COUNT(DISTINCT call_id) FROM call_turns c WHERE c.user_id=u.id) calls,"
                    "(SELECT COUNT(*) FROM call_turns c WHERE c.user_id=u.id) turns,"
                    "(SELECT e.status FROM entitlements e WHERE e.user_id=u.id "
                    " AND e.offer_id=? LIMIT 1) access,"
                    "(SELECT COALESCE(SUM(amount_cents-refunded_cents),0) FROM payments p "
                    " WHERE p.user_id=u.id AND p.livemode=1 AND p.disputed=0) paid_cents,"
                    "(SELECT MAX(ev.created_at) FROM events ev WHERE ev.user_id=u.id) last_seen "
                    "FROM users u ORDER BY u.created_at DESC LIMIT 200",
                    (FOUNDING_OFFER_ID,),
                )
            ]
            events = [
                dict(row)
                for row in db.execute(
                    "SELECT e.created_at,e.event_type,e.details,u.email "
                    "FROM events e LEFT JOIN users u ON u.id=e.user_id "
                    "ORDER BY e.id DESC LIMIT 80"
                )
            ]
            turns = [
                dict(row)
                for row in db.execute(
                    "SELECT c.created_at,u.email,c.call_id,c.provider,"
                    "c.transcript,c.reply,c.hermes_used "
                    "FROM call_turns c JOIN users u ON u.id=c.user_id "
                    "ORDER BY c.id DESC LIMIT 60"
                )
            ]
        self.json_response(
            HTTPStatus.OK, {"users": users, "events": events, "call_turns": turns}
        )

    def handle_calls(self) -> None:
        user = self.require_user()
        if not user:
            return
        with connect_db() as db:
            turns = db.execute(
                "SELECT call_id,provider,transcript,reply,hermes_used,created_at "
                "FROM call_turns WHERE user_id=? ORDER BY id DESC LIMIT 60",
                (user["id"],),
            ).fetchall()
            total_calls = db.execute(
                "SELECT COUNT(DISTINCT call_id) n FROM call_turns WHERE user_id=?",
                (user["id"],),
            ).fetchone()["n"]
            connected = [
                row["provider"]
                for row in db.execute(
                    "SELECT provider FROM integrations WHERE user_id=? AND status='connected'",
                    (user["id"],),
                )
            ]
        self.json_response(
            HTTPStatus.OK,
            {
                "total_calls": total_calls,
                "connected_services": connected,
                "turns": [
                    {
                        "call_id": row["call_id"],
                        "provider": row["provider"],
                        "you": row["transcript"],
                        "consierge": row["reply"],
                        "hermes_used": bool(row["hermes_used"]),
                        "created_at": row["created_at"],
                    }
                    for row in turns
                ],
            },
        )

    def handle_events(self) -> None:
        user = self.require_user()
        if not user:
            return
        with connect_db() as db:
            rows = db.execute(
                "SELECT event_type,details,created_at FROM events WHERE user_id=? "
                "ORDER BY id DESC LIMIT 30",
                (user["id"],),
            ).fetchall()
        self.json_response(
            HTTPStatus.OK,
            {
                "events": [
                    {
                        "type": row["event_type"],
                        "details": json.loads(row["details"]),
                        "created_at": row["created_at"],
                    }
                    for row in rows
                ]
            },
        )

    def handle_integrations(self) -> None:
        user = self.require_user()
        if not user:
            return
        with connect_db() as db:
            rows = db.execute(
                "SELECT provider,status,updated_at FROM integrations WHERE user_id=?",
                (user["id"],),
            ).fetchall()
        present = {row["provider"]: dict(row) for row in rows}
        self.json_response(
            HTTPStatus.OK,
            {
                "connections": [
                    present.get(provider)
                    or {"provider": provider, "status": "available" if COMPOSIO_API_KEY and config else "setup_required"}
                    for provider, config in COMPOSIO_AUTH_CONFIGS.items()
                ]
            },
        )

    def handle_connect(self, provider: str) -> None:
        user = self.require_user()
        if not user:
            return
        provider = provider.lower()
        auth_config = COMPOSIO_AUTH_CONFIGS.get(provider)
        if not auth_config or not COMPOSIO_API_KEY:
            self.json_response(
                HTTPStatus.SERVICE_UNAVAILABLE,
                {
                    "error": f"{provider.title()} secure connection is awaiting Composio project configuration",
                    "code": "integration_setup_required",
                },
            )
            return
        state = sign_oauth_state(user["id"], provider)
        callback = (
            PUBLIC_BASE_URL
            + "api/connect/callback?"
            + urllib.parse.urlencode({"provider": provider, "state": state})
        )
        try:
            result = external_json(
                "https://backend.composio.dev/api/v3/connected_accounts/link",
                method="POST",
                headers={"x-api-key": COMPOSIO_API_KEY},
                payload={
                    "user_id": user["id"],
                    "auth_config_id": auth_config,
                    "callback_url": callback,
                },
            )
            redirect_url = result.get("redirect_url") or result.get("redirectUrl")
            if not redirect_url:
                raise ValueError("Composio did not return a redirect URL")
            log_event("integration_started", user_id=user["id"], details={"provider": provider})
            self.json_response(HTTPStatus.OK, {"redirect_url": redirect_url, "url": redirect_url})
        except Exception:
            self.json_response(
                HTTPStatus.BAD_GATEWAY,
                {"error": "The secure connection service is temporarily unavailable"},
            )

    def handle_composio_callback(self, query: dict[str, list[str]]) -> None:
        provider = (query.get("provider") or [""])[0].lower()
        state = (query.get("state") or [""])[0]
        user_id = verify_oauth_state(state, provider)
        callback_connected_id = (
            (query.get("connectedAccountId") or query.get("connected_account_id") or [""])[0]
        )
        if not user_id or provider not in COMPOSIO_AUTH_CONFIGS:
            self.redirect(PUBLIC_BASE_URL + "?connection=invalid")
            return
        connected_id = ""
        auth_config = COMPOSIO_AUTH_CONFIGS.get(provider, "")
        if COMPOSIO_API_KEY and auth_config:
            try:
                listed = external_json(
                    "https://backend.composio.dev/api/v3/connected_accounts?"
                    + urllib.parse.urlencode(
                        {
                            "user_ids": user_id,
                            "auth_config_ids": auth_config,
                            "statuses": "ACTIVE",
                            "limit": 100,
                        }
                    ),
                    headers={"x-api-key": COMPOSIO_API_KEY},
                )
                toolkit = COMPOSIO_TOOLKITS.get(provider)
                match = next(
                    (
                        item
                        for item in listed.get("items", [])
                        if item.get("status") == "ACTIVE"
                        and item.get("user_id") == user_id
                        and (item.get("auth_config") or {}).get("id") == auth_config
                        and (
                            (item.get("toolkit") or {}).get("slug")
                            if isinstance(item.get("toolkit"), dict)
                            else item.get("toolkit")
                        )
                        == toolkit
                        and (
                            not callback_connected_id
                            or item.get("id") == callback_connected_id
                        )
                    ),
                    None,
                )
                connected_id = (match or {}).get("id", "")
            except Exception:
                connected_id = ""
        if not connected_id:
            self.redirect(PUBLIC_BASE_URL + "?connection=pending")
            return
        created = now_iso()
        with connect_db() as db:
            db.execute(
                "INSERT INTO integrations(user_id,provider,status,connected_account_id,created_at,updated_at) "
                "VALUES(?,?,?,?,?,?) ON CONFLICT(user_id,provider) DO UPDATE SET "
                "status=excluded.status, connected_account_id=excluded.connected_account_id, "
                "updated_at=excluded.updated_at",
                (user_id, provider, "connected", connected_id or None, created, created),
            )
        log_event("integration_connected", user_id=user_id, details={"provider": provider})
        self.redirect(PUBLIC_BASE_URL + "?connected=" + urllib.parse.quote(provider))

    def handle_phone_verify(self, data: dict[str, Any]) -> None:
        user = self.require_user()
        if not user:
            return
        if self.rate_limited(f"phone_verify:{user['id']}", 3, 3600):
            self.json_response(
                HTTPStatus.TOO_MANY_REQUESTS,
                {"error": "Verification limit reached; try again in an hour"},
            )
            return
        phone = normalize_phone(str(data.get("phone", "")))
        if not phone:
            self.json_response(
                HTTPStatus.BAD_REQUEST,
                {"error": "Use an international phone number, for example +33612345678"},
            )
            return
        if not twilio_configured():
            self.json_response(
                HTTPStatus.SERVICE_UNAVAILABLE,
                {"error": "Phone verification is being configured"},
            )
            return
        with connect_db() as db:
            taken = db.execute(
                "SELECT 1 FROM users WHERE phone=? AND phone_verified_at IS NOT NULL "
                "AND id != ?",
                (phone, user["id"]),
            ).fetchone()
        if taken:
            self.json_response(
                HTTPStatus.CONFLICT,
                {"error": "This number is already linked to another account"},
            )
            return
        code = f"{secrets.randbelow(1_000_000):06d}"
        salt = APP_SECRET.encode()
        code_hash = hashlib.sha256(salt + code.encode() + phone.encode()).hexdigest()
        try:
            place_verification_call(phone, code)
        except Exception:
            self.json_response(
                HTTPStatus.BAD_GATEWAY,
                {"error": "The verification call could not be placed"},
            )
            return
        with connect_db() as db:
            db.execute(
                "INSERT INTO phone_verifications(user_id,phone,code_hash,attempts,expires_at,created_at) "
                "VALUES(?,?,?,0,?,?) ON CONFLICT(user_id) DO UPDATE SET "
                "phone=excluded.phone, code_hash=excluded.code_hash, attempts=0, "
                "expires_at=excluded.expires_at, created_at=excluded.created_at",
                (user["id"], phone, code_hash, int(time.time()) + 600, now_iso()),
            )
        log_event("phone_verification_started", user_id=user["id"])
        self.json_response(
            HTTPStatus.OK,
            {
                "ok": True,
                "message": f"Consierge is calling {phone} with your six-digit code.",
            },
        )

    def handle_phone_confirm(self, data: dict[str, Any]) -> None:
        user = self.require_user()
        if not user:
            return
        code = re.sub(r"\D", "", str(data.get("code", "")))[:6]
        with connect_db() as db:
            row = db.execute(
                "SELECT * FROM phone_verifications WHERE user_id=?", (user["id"],)
            ).fetchone()
        if not row or row["expires_at"] < int(time.time()) or row["attempts"] >= 5:
            self.json_response(
                HTTPStatus.BAD_REQUEST,
                {"error": "Request a new verification code", "code": "verification_expired"},
            )
            return
        salt = APP_SECRET.encode()
        expected = hashlib.sha256(salt + code.encode() + row["phone"].encode()).hexdigest()
        if not code or not hmac.compare_digest(expected, row["code_hash"]):
            with connect_db() as db:
                db.execute(
                    "UPDATE phone_verifications SET attempts=attempts+1 WHERE user_id=?",
                    (user["id"],),
                )
            self.json_response(HTTPStatus.BAD_REQUEST, {"error": "That code does not match"})
            return
        verified_at = now_iso()
        with connect_db() as db:
            taken = db.execute(
                "SELECT 1 FROM users WHERE phone=? AND phone_verified_at IS NOT NULL AND id != ?",
                (row["phone"], user["id"]),
            ).fetchone()
            if taken:
                self.json_response(
                    HTTPStatus.CONFLICT,
                    {"error": "This number is already linked to another account"},
                )
                return
            db.execute(
                "UPDATE users SET phone=?, phone_verified_at=? WHERE id=?",
                (row["phone"], verified_at, user["id"]),
            )
            db.execute("DELETE FROM phone_verifications WHERE user_id=?", (user["id"],))
        log_event("phone_verified", user_id=user["id"])
        message = "Your number is verified."
        if twilio_configured():
            try:
                twilio_request(
                    "/Calls.json",
                    {
                        "To": row["phone"],
                        "From": TWILIO_PHONE_NUMBER,
                        "Url": PUBLIC_BASE_URL + "api/twilio/voice",
                        "Method": "POST",
                    },
                )
                log_event("onboarding_call_placed", user_id=user["id"])
                message = "Your number is verified. Consierge is calling you now to get acquainted."
            except Exception:
                pass
        with connect_db() as db:
            refreshed = db.execute("SELECT * FROM users WHERE id=?", (user["id"],)).fetchone()
        self.json_response(
            HTTPStatus.OK,
            {"ok": True, "message": message, "user": self.user_payload(refreshed)},
        )

    def handle_account_delete(self) -> None:
        user = self.require_user()
        if not user:
            return
        if user["email"].lower() in ADMIN_EMAILS:
            self.json_response(
                HTTPStatus.FORBIDDEN,
                {"error": "Admin accounts cannot self-delete; remove the admin role first"},
            )
            return
        with connect_db() as db:
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("DELETE FROM sessions WHERE user_id=?", (user["id"],))
            db.execute("DELETE FROM users WHERE id=?", (user["id"],))
        log_event("account_deleted", details={"email_domain": user["email"].partition("@")[2]})
        self.json_response(
            HTTPStatus.OK,
            {"ok": True, "message": "Your account and all its data are deleted."},
            cookie=f"{COOKIE_NAME}=; Path=/consierge/; Max-Age=0; HttpOnly; Secure; SameSite=Lax",
        )

    def handle_daily_call_setting(self, data: dict[str, Any]) -> None:
        user = self.require_user()
        if not user:
            return
        enabled = bool(data.get("enabled"))
        if enabled and (not user["phone_verified_at"] or not self.has_active_entitlement(user["id"])):
            self.json_response(
                HTTPStatus.FORBIDDEN,
                {"error": "Daily calls need a verified phone and active founding access"},
            )
            return
        hour = None
        if enabled:
            try:
                hour = int(data.get("hour_utc", 7)) % 24
            except (TypeError, ValueError):
                hour = 7
        with connect_db() as db:
            db.execute(
                "UPDATE users SET daily_call_hour_utc=? WHERE id=?", (hour, user["id"])
            )
        log_event(
            "daily_call_setting", user_id=user["id"], details={"hour_utc": hour}
        )
        self.json_response(
            HTTPStatus.OK,
            {
                "ok": True,
                "message": (
                    f"Consierge will call you daily around {hour:02d}:00 UTC."
                    if hour is not None
                    else "Daily calls are off."
                ),
            },
        )

    def handle_call(self, data: dict[str, Any]) -> None:
        user = self.require_user()
        if not user:
            return
        with connect_db() as db:
            prior_calls = db.execute(
                "SELECT COUNT(DISTINCT call_id) n FROM call_turns WHERE user_id=?",
                (user["id"],),
            ).fetchone()["n"]
        if prior_calls > 0 and not self.require_active_entitlement(user):
            return
        if not user["phone_verified_at"] or not user["phone"]:
            self.json_response(
                HTTPStatus.FORBIDDEN,
                {
                    "error": "Verify your phone number first so Consierge only calls you",
                    "code": "phone_verification_required",
                },
            )
            return
        requested = normalize_phone(str(data.get("phone") or user["phone"]))
        if requested != user["phone"]:
            self.json_response(
                HTTPStatus.FORBIDDEN,
                {
                    "error": "Consierge only calls your verified number; verify a new number to change it",
                    "code": "phone_verification_required",
                },
            )
            return
        phone = user["phone"]
        if not twilio_configured() and not all(
            (AGENTPHONE_API_KEY, AGENTPHONE_AGENT_ID, AGENTPHONE_NUMBER_ID)
        ):
            self.json_response(
                HTTPStatus.SERVICE_UNAVAILABLE,
                {"error": "The private call line is being configured", "code": "call_setup_required"},
            )
            return
        with connect_db() as db:
            recent_calls = db.execute(
                "SELECT COUNT(*) n FROM events WHERE user_id=? AND event_type='call_started' "
                "AND created_at >= ?",
                (user["id"], (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat(timespec="seconds")),
            ).fetchone()["n"]
        if recent_calls >= 3:
            self.json_response(HTTPStatus.TOO_MANY_REQUESTS, {"error": "Call limit reached; try later"})
            return
        greeting = call_greeting(user)
        try:
            if twilio_configured():
                result = twilio_request(
                    "/Calls.json",
                    {
                        "To": phone,
                        "From": TWILIO_PHONE_NUMBER,
                        "Url": PUBLIC_BASE_URL + "api/twilio/voice",
                        "Method": "POST",
                    },
                )
                provider = "twilio"
                call_id = result.get("sid")
                from_number = TWILIO_PHONE_NUMBER
            else:
                result = agentphone_request(
                    "/calls",
                    {
                        "agentId": AGENTPHONE_AGENT_ID,
                        "toNumber": phone,
                        "fromNumberId": AGENTPHONE_NUMBER_ID,
                        "initialGreeting": greeting,
                    },
                )
                provider = "agentphone"
                call_id = result.get("id")
                from_number = AGENTPHONE_PHONE_NUMBER
            with connect_db() as db:
                db.execute("UPDATE users SET phone=? WHERE id=?", (phone, user["id"]))
            log_event(
                "call_started",
                user_id=user["id"],
                details={"provider": provider, "call_id": call_id},
            )
            self.json_response(
                HTTPStatus.CREATED,
                {
                    "ok": True,
                    "status": "calling",
                    "message": "Consierge is calling now with your live briefing.",
                    "call_id": call_id,
                    "from": from_number or None,
                },
            )
        except Exception:
            self.json_response(HTTPStatus.BAD_GATEWAY, {"error": "The call could not be started"})

    def twiml_response(self, xml: str) -> None:
        body = xml.encode()
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "application/xml; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def handle_twilio_voice(self, path: str) -> None:
        try:
            raw = self.raw_body()
        except ValueError:
            self.json_response(HTTPStatus.BAD_REQUEST, {"error": "Invalid request"})
            return
        params = urllib.parse.parse_qsl(raw.decode(), keep_blank_values=True)
        if not verify_twilio_signature(
            PUBLIC_BASE_URL + "api" + path,
            params,
            self.headers.get("X-Twilio-Signature", ""),
        ):
            self.json_response(HTTPStatus.UNAUTHORIZED, {"error": "Invalid signature"})
            return
        data = dict(params)
        candidate_phones = [
            phone
            for phone in (
                normalize_phone(str(data.get(key, ""))) for key in ("To", "From")
            )
            if phone and phone != TWILIO_PHONE_NUMBER
        ]
        user = None
        if candidate_phones:
            with connect_db() as db:
                placeholders = ",".join("?" for _ in candidate_phones)
                user = db.execute(
                    f"SELECT * FROM users WHERE phone IN ({placeholders}) "
                    "AND phone_verified_at IS NOT NULL LIMIT 1",
                    candidate_phones,
                ).fetchone()
        if not user:
            self.twiml_response(
                twiml_hangup(
                    "This private line does not recognize the caller. "
                    "Please use the Consierge app first."
                )
            )
            return
        current_call = str(data.get("CallSid", ""))[:64]
        if not self.has_active_entitlement(user["id"]):
            with connect_db() as db:
                other_calls = db.execute(
                    "SELECT COUNT(DISTINCT call_id) n FROM call_turns "
                    "WHERE user_id=? AND call_id != ?",
                    (user["id"], current_call),
                ).fetchone()["n"]
            if other_calls > 0:
                self.twiml_response(
                    twiml_hangup(
                        "Your welcome call is complete. Founding access in the "
                        "Consierge app unlocks the full private line."
                    )
                )
                return
        if path in ("/twilio/voice", "/twilio/checkin"):
            if path == "/twilio/checkin":
                first = user["name"].split()[0]
                greeting = (
                    f"Good evening {first}, it's Consierge. How are you, darling? "
                    "Take it easy on yourself today. Anything I can take off "
                    "your plate before tomorrow?"
                )
            else:
                greeting = call_greeting(user)
            call_sid = str(data.get("CallSid", ""))[:64]
            log_event(
                "call_answered",
                user_id=user["id"],
                details={"provider": "twilio", "call_id": call_sid},
            )
            record_call_turn(
                user["id"], call_sid, "twilio", "(call opened)", greeting, False
            )
            self.twiml_response(twiml_gather(greeting))
            return
        transcript = str(data.get("SpeechResult", "")).strip()
        if not transcript:
            self.twiml_response(
                twiml_gather("I didn't catch that. Please say it once more.")
            )
            return
        reply, hermes_used = voice_turn_reply(
            user,
            transcript,
            call_id=str(data.get("CallSid", ""))[:64],
            provider="twilio",
        )
        log_event(
            "phone_turn",
            user_id=user["id"],
            details={"hermes_used": hermes_used, "channel": "voice", "provider": "twilio"},
        )
        self.twiml_response(twiml_gather(reply))

    def handle_agentphone_webhook(self) -> None:
        try:
            raw = self.raw_body()
        except ValueError:
            self.json_response(HTTPStatus.BAD_REQUEST, {"error": "Invalid request"})
            return
        signature = self.headers.get("X-Webhook-Signature", "")
        timestamp = self.headers.get("X-Webhook-Timestamp", "")
        webhook_id = self.headers.get("X-Webhook-ID", "")
        try:
            fresh = abs(time.time() - int(timestamp)) <= 300
        except ValueError:
            fresh = False
        expected = hmac.new(
            AGENTPHONE_WEBHOOK_SECRET.encode(),
            f"{timestamp}.".encode() + raw,
            hashlib.sha256,
        ).hexdigest()
        if (
            not AGENTPHONE_WEBHOOK_SECRET
            or not fresh
            or not hmac.compare_digest(signature, f"sha256={expected}")
        ):
            self.json_response(HTTPStatus.UNAUTHORIZED, {"error": "Invalid signature"})
            return
        if webhook_id:
            with connect_db() as db:
                found = db.execute(
                    "SELECT 1 FROM processed_webhooks WHERE webhook_id=?", (webhook_id,)
                ).fetchone()
                if found:
                    self.json_response(HTTPStatus.OK, {"ok": True, "duplicate": True})
                    return
                db.execute(
                    "INSERT INTO processed_webhooks(webhook_id,created_at) VALUES(?,?)",
                    (webhook_id, now_iso()),
                )
        try:
            payload = json.loads(raw.decode())
        except json.JSONDecodeError:
            self.json_response(HTTPStatus.BAD_REQUEST, {"error": "Invalid payload"})
            return
        event = payload.get("event")
        data = payload.get("data") or {}
        candidate_phones = [normalize_phone(str(data.get(k, ""))) for k in ("from", "to")]
        candidate_phones = [phone for phone in candidate_phones if phone]
        user = None
        if candidate_phones:
            with connect_db() as db:
                placeholders = ",".join("?" for _ in candidate_phones)
                user = db.execute(
                    f"SELECT * FROM users WHERE phone IN ({placeholders}) "
                    "AND phone_verified_at IS NOT NULL LIMIT 1",
                    candidate_phones,
                ).fetchone()
        if event == "agent.call_ended":
            log_event(
                "call_completed",
                user_id=user["id"] if user else None,
                details={"provider": "agentphone", "duration": data.get("durationSeconds")},
            )
            self.json_response(HTTPStatus.OK, {"ok": True})
            return
        if event != "agent.message" or payload.get("channel") != "voice":
            self.json_response(HTTPStatus.OK, {"ok": True})
            return
        if not user:
            self.json_response(
                HTTPStatus.OK,
                {"text": "This private line does not recognize the caller. Please use the Consierge app first.", "hangup": True},
            )
            return
        if not self.has_active_entitlement(user["id"]):
            self.json_response(
                HTTPStatus.OK,
                {
                    "text": "Your private-service access is not active. Please renew in the Consierge app.",
                    "hangup": True,
                },
            )
            return
        transcript = str(data.get("transcript", "")).strip()
        if not transcript:
            self.json_response(HTTPStatus.OK, {"text": "I didn't catch that. Please say it once more."})
            return
        reply, hermes_used = voice_turn_reply(
            user,
            transcript,
            call_id=str(data.get("callId") or data.get("call_id") or "agentphone")[:64],
            provider="agentphone",
        )
        log_event(
            "phone_turn",
            user_id=user["id"],
            details={"hermes_used": hermes_used, "channel": "voice"},
        )
        self.json_response(HTTPStatus.OK, {"text": reply})

    def handle_stripe_webhook(self) -> None:
        try:
            raw = self.raw_body()
        except ValueError:
            self.json_response(HTTPStatus.BAD_REQUEST, {"error": "Invalid request"})
            return
        if not verify_stripe_signature(
            raw,
            self.headers.get("Stripe-Signature", ""),
            STRIPE_WEBHOOK_SECRET,
        ):
            self.json_response(HTTPStatus.UNAUTHORIZED, {"error": "Invalid signature"})
            return
        try:
            event = json.loads(raw.decode())
        except (UnicodeDecodeError, json.JSONDecodeError):
            self.json_response(HTTPStatus.BAD_REQUEST, {"error": "Invalid payload"})
            return
        event_id = str(event.get("id") or "")
        if not event_id.startswith("evt_"):
            self.json_response(HTTPStatus.BAD_REQUEST, {"error": "Invalid event"})
            return
        webhook_key = "stripe:" + event_id
        with connect_db() as db:
            if db.execute(
                "SELECT 1 FROM processed_webhooks WHERE webhook_id=?", (webhook_key,)
            ).fetchone():
                self.json_response(HTTPStatus.OK, {"ok": True, "duplicate": True})
                return

        event_type = str(event.get("type") or "")
        session = ((event.get("data") or {}).get("object") or {})
        paid = False
        inserted = False
        result = "ignored"
        if event_type in (
            "checkout.session.completed",
            "checkout.session.async_payment_succeeded",
        ):
            metadata = session.get("metadata") or {}
            if metadata.get("app") == "consierge":
                if not all(
                    (
                        STRIPE_SECRET_KEY,
                        STRIPE_WEBHOOK_SECRET,
                        STRIPE_PRODUCT_ID,
                        STRIPE_PRICE_ID,
                    )
                ):
                    self.json_response(
                        HTTPStatus.SERVICE_UNAVAILABLE,
                        {"error": "Stripe fulfillment is not configured"},
                    )
                    return
                try:
                    session = retrieve_stripe_checkout_session(
                        str(session.get("id") or "")
                    )
                    paid, inserted, result = record_stripe_payment(session)
                except Exception:
                    self.json_response(
                        HTTPStatus.BAD_GATEWAY,
                        {"error": "Could not verify Checkout Session"},
                    )
                    return
                if not paid and result != "payment_pending":
                    self.json_response(
                        HTTPStatus.UNPROCESSABLE_ENTITY,
                        {"error": "Checkout Session did not match the offer"},
                    )
                    return
        elif event_type == "checkout.session.async_payment_failed":
            metadata = session.get("metadata") or {}
            if metadata.get("app") == "consierge":
                result = "payment_failed"
                user_id = str(metadata.get("user_id") or "")
                with connect_db() as db:
                    user_exists = bool(
                        user_id
                        and db.execute(
                            "SELECT 1 FROM users WHERE id=?", (user_id,)
                        ).fetchone()
                    )
                log_event(
                    "payment_failed",
                    user_id=user_id if user_exists else None,
                    details={"provider": "stripe", "offer": FOUNDING_OFFER_ID},
                )
        elif event_type == "charge.refunded" or event_type.startswith(
            "charge.dispute."
        ):
            try:
                authoritative_adjustment = retrieve_stripe_adjustment(
                    event_type, session
                )
                matched, result = reconcile_stripe_adjustment(
                    event_type, authoritative_adjustment
                )
                payment_intent_id = stripe_id(
                    authoritative_adjustment.get("payment_intent")
                )
                if not matched and is_consierge_payment_intent(payment_intent_id):
                    self.json_response(
                        HTTPStatus.CONFLICT,
                        {"error": "Payment state is not ready for reconciliation"},
                    )
                    return
            except Exception:
                self.json_response(
                    HTTPStatus.BAD_GATEWAY,
                    {"error": "Could not reconcile payment state"},
                )
                return

        with connect_db() as db:
            db.execute(
                "INSERT OR IGNORE INTO processed_webhooks(webhook_id,created_at) VALUES(?,?)",
                (webhook_key, now_iso()),
            )
        self.json_response(
            HTTPStatus.OK,
            {"ok": True, "paid": paid, "recorded": inserted, "status": result},
        )

    def handle_checkout(self) -> None:
        user = self.require_user()
        if not user:
            return
        with connect_db() as db:
            prior_payment = db.execute(
                "SELECT status,amount_cents,refunded_cents,disputed FROM payments "
                "WHERE user_id=? AND offer_id=? AND livemode=1 ORDER BY id DESC LIMIT 1",
                (user["id"], FOUNDING_OFFER_ID),
            ).fetchone()
        if (
            prior_payment
            and not prior_payment["disputed"]
            and prior_payment["status"] in ("paid", "partially_refunded")
            and prior_payment["amount_cents"] > prior_payment["refunded_cents"]
        ):
            self.json_response(
                HTTPStatus.OK,
                {
                    "ok": True,
                    "paid": True,
                    "status": "complete",
                    "message": "Your founding access is already confirmed.",
                },
            )
            return
        if prior_payment:
            self.json_response(
                HTTPStatus.CONFLICT,
                {
                    "error": "This founding-access purchase needs a manual review before it can be renewed",
                    "code": "manual_review_required",
                },
            )
            return
        if not STRIPE_SECRET_KEY and DODO_CHECKOUT_URL:
            log_event("checkout_started", user_id=user["id"], details={"provider": "dodo"})
            self.json_response(HTTPStatus.OK, {"redirect_url": DODO_CHECKOUT_URL, "url": DODO_CHECKOUT_URL})
            return
        if not STRIPE_SECRET_KEY:
            log_event(
                "founding_access_requested",
                user_id=user["id"],
                details={"offer": "90_day_private_beta", "price_cents": FOUNDING_PRICE_CENTS},
            )
            self.json_response(
                HTTPStatus.ACCEPTED,
                {
                    "ok": True,
                    "status": "requested",
                    "message": "Your founding-access request is recorded. No payment has been taken; we will send the secure checkout when it opens.",
                },
            )
            return
        if not all(
            (
                STRIPE_WEBHOOK_SECRET,
                STRIPE_PRODUCT_ID,
                STRIPE_PRICE_ID,
            )
        ):
            self.json_response(
                HTTPStatus.SERVICE_UNAVAILABLE,
                {"error": "The secure founding-access checkout is being configured"},
            )
            return
        try:
            validate_stripe_catalog()
        except Exception:
            self.json_response(
                HTTPStatus.SERVICE_UNAVAILABLE,
                {"error": "The founding-access catalog could not be verified"},
            )
            return
        try:
            result = stripe_request(
                "checkout/sessions",
                method="POST",
                form={
                    "mode": "payment",
                    "success_url": PUBLIC_BASE_URL + "?checkout=success&session_id={CHECKOUT_SESSION_ID}",
                    "cancel_url": PUBLIC_BASE_URL + "?checkout=cancelled",
                    "customer_email": user["email"],
                    "customer_creation": "always",
                    "client_reference_id": user["id"],
                    "metadata[app]": "consierge",
                    "metadata[user_id]": user["id"],
                    "metadata[offer_id]": FOUNDING_OFFER_ID,
                    "metadata[price_id]": STRIPE_PRICE_ID,
                    "allow_promotion_codes": "true",
                    "payment_intent_data[metadata][app]": "consierge",
                    "payment_intent_data[metadata][user_id]": user["id"],
                    "payment_intent_data[metadata][offer_id]": FOUNDING_OFFER_ID,
                    "line_items[0][price]": STRIPE_PRICE_ID,
                    "line_items[0][quantity]": 1,
                },
                idempotency_key=(
                    f"consierge:v1:{FOUNDING_OFFER_ID}:{user['id']}"
                ),
            )
            log_event("checkout_started", user_id=user["id"], details={"provider": "stripe"})
            self.json_response(HTTPStatus.OK, {"redirect_url": result["url"], "url": result["url"]})
        except Exception:
            self.json_response(HTTPStatus.BAD_GATEWAY, {"error": "Checkout is temporarily unavailable"})

    def handle_checkout_verify(self, data: dict[str, Any]) -> None:
        user = self.require_user()
        if not user:
            return
        session_id = str(data.get("session_id", ""))[:255]
        if not session_id or not STRIPE_SECRET_KEY:
            self.json_response(HTTPStatus.BAD_REQUEST, {"error": "Invalid checkout session"})
            return
        try:
            result = retrieve_stripe_checkout_session(session_id)
            if result.get("client_reference_id") != user["id"]:
                raise ValueError("Checkout owner mismatch")
            paid, inserted, status = record_stripe_payment(result)
            self.json_response(
                HTTPStatus.OK,
                {"paid": paid, "recorded": inserted, "status": status},
            )
        except Exception:
            self.json_response(HTTPStatus.BAD_GATEWAY, {"error": "Could not verify payment"})

    def handle_proof(self) -> None:
        with connect_db() as db:
            totals = {
                "accounts": db.execute("SELECT COUNT(*) n FROM users").fetchone()["n"],
                "activated_signups": db.execute(
                    "SELECT COUNT(*) n FROM users WHERE activated_at IS NOT NULL"
                ).fetchone()["n"],
                "hermes_briefings": db.execute(
                    "SELECT COUNT(*) n FROM briefings WHERE hermes_used=1"
                ).fetchone()["n"],
                "waitlist": db.execute("SELECT COUNT(*) n FROM waitlist").fetchone()["n"],
                "connected_accounts": db.execute(
                    "SELECT COUNT(*) n FROM integrations WHERE status='connected'"
                ).fetchone()["n"],
                "payments": db.execute(
                    "SELECT COUNT(*) n FROM payments WHERE livemode=1 AND disputed=0 "
                    "AND status IN ('paid','partially_refunded') AND amount_cents>refunded_cents"
                ).fetchone()["n"],
                "revenue_cents": db.execute(
                    "SELECT COALESCE(SUM(CASE WHEN disputed=0 AND amount_cents>refunded_cents "
                    "THEN amount_cents-refunded_cents ELSE 0 END),0) n FROM payments "
                    "WHERE livemode=1"
                ).fetchone()["n"],
                "active_founding_access": db.execute(
                    "SELECT COUNT(*) n FROM entitlements WHERE offer_id=? "
                    "AND status='active' AND ends_at>?",
                    (FOUNDING_OFFER_ID, now_iso()),
                ).fetchone()["n"],
                "unique_visitors": db.execute(
                    "SELECT COUNT(DISTINCT anonymous_id) n FROM events "
                    "WHERE event_type='page_view' AND anonymous_id IS NOT NULL"
                ).fetchone()["n"],
            }
            recent = db.execute(
                "SELECT e.event_type,e.created_at,u.email FROM events e "
                "LEFT JOIN users u ON u.id=e.user_id "
                "WHERE e.event_type IN ('account_created','first_use','integration_connected',"
                "'payment_completed','payment_refunded','payment_dispute_updated') "
                "ORDER BY e.id DESC LIMIT 12"
            ).fetchall()
        log_event("proof_viewed", details={"public": True})
        self.json_response(
            HTTPStatus.OK,
            {
                "generated_at": now_iso(),
                "totals": totals,
                "recent_verified_events": [
                    {
                        "type": row["event_type"],
                        "account": mask_email(row["email"]) if row["email"] else None,
                        "created_at": row["created_at"],
                    }
                    for row in recent
                ],
                "definitions": {
                    "activated_signups": "Account plus first completed situational briefing",
                    "revenue": "Server-verified paid checkout sessions only",
                    "active_founding_access": "Paid 90-day entitlements that have not expired",
                    "privacy": "Public proof masks account identities",
                },
            },
        )


def main() -> None:
    if not APP_SECRET:
        raise SystemExit("CONSIERGE_APP_SECRET is required")
    init_db()
    if twilio_configured():
        import threading

        threading.Thread(target=daily_call_loop, daemon=True).start()
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    print(f"Consierge listening on http://{HOST}:{PORT}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
