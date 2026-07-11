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
DODO_CHECKOUT_URL = os.getenv("DODO_CHECKOUT_URL", "")
STRIPE_SECRET_KEY = os.getenv("STRIPE_SECRET_KEY", "")
FOUNDING_PRICE_CENTS = int(os.getenv("FOUNDING_PRICE_CENTS", "4900"))
FOUNDING_CURRENCY = os.getenv("FOUNDING_CURRENCY", "eur").lower()
AGENTPHONE_API_KEY = os.getenv("AGENTPHONE_API_KEY", "")
AGENTPHONE_BASE_URL = os.getenv("AGENTPHONE_BASE_URL", "https://api.agentphone.ai/v1").rstrip("/")
AGENTPHONE_AGENT_ID = os.getenv("AGENTPHONE_AGENT_ID", "")
AGENTPHONE_NUMBER_ID = os.getenv("AGENTPHONE_NUMBER_ID", "")
AGENTPHONE_PHONE_NUMBER = os.getenv("AGENTPHONE_PHONE_NUMBER", "")
AGENTPHONE_WEBHOOK_SECRET = os.getenv("AGENTPHONE_WEBHOOK_SECRET", "")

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
            CREATE TABLE IF NOT EXISTS payments (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
              provider TEXT NOT NULL,
              provider_reference TEXT NOT NULL UNIQUE,
              amount_cents INTEGER NOT NULL,
              currency TEXT NOT NULL,
              status TEXT NOT NULL,
              created_at TEXT NOT NULL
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
        else:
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


def sign_oauth_state(user_id: str, provider: str) -> str:
    payload = f"{user_id}|{provider}|{int(time.time())}"
    signature = hmac.new(APP_SECRET.encode(), payload.encode(), hashlib.sha256).hexdigest()
    return base64.urlsafe_b64encode(f"{payload}|{signature}".encode()).decode().rstrip("=")


def verify_oauth_state(state: str, provider: str) -> str | None:
    try:
        padded = state + "=" * (-len(state) % 4)
        raw = base64.urlsafe_b64decode(padded).decode()
        user_id, state_provider, stamp, signature = raw.split("|", 3)
        payload = f"{user_id}|{state_provider}|{stamp}"
        expected = hmac.new(
            APP_SECRET.encode(), payload.encode(), hashlib.sha256
        ).hexdigest()
        if not hmac.compare_digest(expected, signature):
            return None
        if state_provider != provider or time.time() - int(stamp) > 900:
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

    def redirect(self, location: str) -> None:
        self.send_response(HTTPStatus.SEE_OTHER)
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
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
                "SELECT COALESCE(SUM(amount_cents),0) total FROM payments "
                "WHERE user_id=? AND status='paid'",
                (user["id"],),
            ).fetchone()["total"]
        return {
            "id": user["id"],
            "name": user["name"],
            "email": user["email"],
            "created_at": user["created_at"],
            "activated_at": user["activated_at"],
            "activated": bool(user["activated_at"]),
            "phone": user["phone"],
            "integrations": integrations,
            "paid_cents": paid,
            "call_available": bool(
                AGENTPHONE_API_KEY and AGENTPHONE_AGENT_ID and AGENTPHONE_NUMBER_ID
            ),
        }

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
        elif path in ("/events", "/audit"):
            self.handle_events()
        elif path == "/briefing":
            self.handle_latest_briefing()
        elif path == "/proof":
            self.handle_proof()
        elif path == "/connect/callback":
            self.handle_composio_callback(query)
        else:
            self.json_response(HTTPStatus.NOT_FOUND, {"error": "Not found"})

    def do_POST(self) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path.rstrip("/") or "/"
        if path == "/agentphone/webhook":
            self.handle_agentphone_webhook()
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
        else:
            self.json_response(HTTPStatus.NOT_FOUND, {"error": "Not found"})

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
        connected_id = (
            (query.get("connectedAccountId") or query.get("connected_account_id") or [""])[0]
        )
        if not user_id or provider not in COMPOSIO_AUTH_CONFIGS:
            self.redirect(PUBLIC_BASE_URL + "?connection=invalid")
            return
        if not connected_id and COMPOSIO_API_KEY:
            try:
                listed = external_json(
                    "https://backend.composio.dev/api/v3/connected_accounts?"
                    + urllib.parse.urlencode({"user_ids": user_id, "limit": 100}),
                    headers={"x-api-key": COMPOSIO_API_KEY},
                )
                toolkit = COMPOSIO_TOOLKITS.get(provider)
                match = next(
                    (
                        item
                        for item in listed.get("items", [])
                        if item.get("status") == "ACTIVE"
                        and (
                            (item.get("toolkit") or {}).get("slug")
                            if isinstance(item.get("toolkit"), dict)
                            else item.get("toolkit")
                        )
                        == toolkit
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

    def handle_call(self, data: dict[str, Any]) -> None:
        user = self.require_user()
        if not user:
            return
        if not user["activated_at"]:
            self.json_response(
                HTTPStatus.BAD_REQUEST,
                {"error": "Create your first live briefing before requesting a call"},
            )
            return
        phone = normalize_phone(str(data.get("phone") or user["phone"] or ""))
        if not phone:
            self.json_response(
                HTTPStatus.BAD_REQUEST,
                {"error": "Use an international phone number, for example +33612345678"},
            )
            return
        if not all((AGENTPHONE_API_KEY, AGENTPHONE_AGENT_ID, AGENTPHONE_NUMBER_ID)):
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
            latest = db.execute(
                "SELECT response FROM briefings WHERE user_id=? ORDER BY created_at DESC LIMIT 1",
                (user["id"],),
            ).fetchone()
        if recent_calls >= 3:
            self.json_response(HTTPStatus.TOO_MANY_REQUESTS, {"error": "Call limit reached; try later"})
            return
        brief = latest["response"] if latest else "I am ready for your priorities."
        greeting = (
            f"Hello {user['name'].split()[0]}, it's Consierge. {brief[:700]} "
            "What would you like me to prepare next?"
        )
        try:
            result = agentphone_request(
                "/calls",
                {
                    "agentId": AGENTPHONE_AGENT_ID,
                    "toNumber": phone,
                    "fromNumberId": AGENTPHONE_NUMBER_ID,
                    "initialGreeting": greeting,
                },
            )
            with connect_db() as db:
                db.execute("UPDATE users SET phone=? WHERE id=?", (phone, user["id"]))
            log_event(
                "call_started",
                user_id=user["id"],
                details={"provider": "agentphone", "call_id": result.get("id")},
            )
            self.json_response(
                HTTPStatus.CREATED,
                {
                    "ok": True,
                    "status": "calling",
                    "message": "Consierge is calling now with your live briefing.",
                    "call_id": result.get("id"),
                    "from": AGENTPHONE_PHONE_NUMBER or None,
                },
            )
        except Exception:
            self.json_response(HTTPStatus.BAD_GATEWAY, {"error": "The call could not be started"})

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
                    f"SELECT * FROM users WHERE phone IN ({placeholders}) LIMIT 1",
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
        transcript = str(data.get("transcript", "")).strip()
        if not transcript:
            self.json_response(HTTPStatus.OK, {"text": "I didn't catch that. Please say it once more."})
            return
        with connect_db() as db:
            history = [
                row["response"]
                for row in db.execute(
                    "SELECT response FROM briefings WHERE user_id=? ORDER BY created_at DESC LIMIT 2",
                    (user["id"],),
                )
            ]
        reply, hermes_used = hermes_brief(
            user["id"],
            user["name"],
            "On a live phone call, the client just said: " + transcript[:1000],
            {},
            history,
            composio_context(user["id"]),
        )
        log_event(
            "phone_turn",
            user_id=user["id"],
            details={"hermes_used": hermes_used, "channel": "voice"},
        )
        self.json_response(HTTPStatus.OK, {"text": reply})

    def handle_checkout(self) -> None:
        user = self.require_user()
        if not user:
            return
        if DODO_CHECKOUT_URL:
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
        auth = base64.b64encode(f"{STRIPE_SECRET_KEY}:".encode()).decode()
        try:
            result = external_json(
                "https://api.stripe.com/v1/checkout/sessions",
                method="POST",
                headers={"Authorization": f"Basic {auth}"},
                form={
                    "mode": "payment",
                    "success_url": PUBLIC_BASE_URL + "?checkout=success&session_id={CHECKOUT_SESSION_ID}",
                    "cancel_url": PUBLIC_BASE_URL + "?checkout=cancelled",
                    "customer_email": user["email"],
                    "client_reference_id": user["id"],
                    "metadata[user_id]": user["id"],
                    "line_items[0][price_data][currency]": FOUNDING_CURRENCY,
                    "line_items[0][price_data][unit_amount]": FOUNDING_PRICE_CENTS,
                    "line_items[0][price_data][product_data][name]": "Consierge Founding Access",
                    "line_items[0][price_data][product_data][description]": "90-day access to the private Consierge beta",
                    "line_items[0][quantity]": 1,
                },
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
        auth = base64.b64encode(f"{STRIPE_SECRET_KEY}:".encode()).decode()
        try:
            result = external_json(
                "https://api.stripe.com/v1/checkout/sessions/" + urllib.parse.quote(session_id),
                headers={"Authorization": f"Basic {auth}"},
            )
            if result.get("client_reference_id") != user["id"]:
                raise ValueError("Checkout owner mismatch")
            paid = result.get("payment_status") == "paid"
            if paid:
                with connect_db() as db:
                    db.execute(
                        "INSERT OR IGNORE INTO payments(user_id,provider,provider_reference,amount_cents,currency,status,created_at) "
                        "VALUES(?,?,?,?,?,?,?)",
                        (
                            user["id"],
                            "stripe",
                            session_id,
                            int(result.get("amount_total") or 0),
                            result.get("currency") or FOUNDING_CURRENCY,
                            "paid",
                            now_iso(),
                        ),
                    )
                log_event("payment_completed", user_id=user["id"], details={"provider": "stripe"})
            self.json_response(HTTPStatus.OK, {"paid": paid})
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
                    "SELECT COUNT(*) n FROM payments WHERE status='paid'"
                ).fetchone()["n"],
                "revenue_cents": db.execute(
                    "SELECT COALESCE(SUM(amount_cents),0) n FROM payments WHERE status='paid'"
                ).fetchone()["n"],
                "unique_visitors": db.execute(
                    "SELECT COUNT(DISTINCT anonymous_id) n FROM events "
                    "WHERE event_type='page_view' AND anonymous_id IS NOT NULL"
                ).fetchone()["n"],
            }
            recent = db.execute(
                "SELECT e.event_type,e.created_at,u.email FROM events e "
                "LEFT JOIN users u ON u.id=e.user_id "
                "WHERE e.event_type IN ('account_created','first_use','integration_connected','payment_completed') "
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
                    "privacy": "Public proof masks account identities",
                },
            },
        )


def main() -> None:
    if not APP_SECRET:
        raise SystemExit("CONSIERGE_APP_SECRET is required")
    init_db()
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    print(f"Consierge listening on http://{HOST}:{PORT}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
