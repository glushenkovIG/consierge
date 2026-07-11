from __future__ import annotations

import json
import hashlib
import hmac
import os
import socket
import subprocess
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]

import server as consierge_server


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class ApiFlowTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = tempfile.TemporaryDirectory()
        cls.port = free_port()
        env = os.environ.copy()
        env.update(
            {
                "CONSIERGE_PORT": str(cls.port),
                "CONSIERGE_DB": str(Path(cls.tmp.name) / "test.sqlite3"),
                "CONSIERGE_APP_SECRET": "test-secret-only",
                "HERMES_API_KEY": "",
                "COMPOSIO_API_KEY": "",
                "STRIPE_SECRET_KEY": "",
            }
        )
        cls.process = subprocess.Popen(
            ["python3", str(ROOT / "server.py")],
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=None,
        )
        for _ in range(50):
            try:
                cls.request("GET", "/health")
                break
            except Exception:
                time.sleep(0.1)
        else:
            raise RuntimeError("test API did not start")

    @classmethod
    def tearDownClass(cls) -> None:
        cls.process.terminate()
        cls.process.wait(timeout=5)
        cls.tmp.cleanup()

    @classmethod
    def request(cls, method: str, path: str, body=None, cookie: str | None = None):
        data = json.dumps(body).encode() if body is not None else None
        headers = {"Content-Type": "application/json"}
        if cookie:
            headers["Cookie"] = cookie
        req = urllib.request.Request(
            f"http://127.0.0.1:{cls.port}{path}", data=data, headers=headers, method=method
        )
        try:
            with urllib.request.urlopen(req, timeout=10) as response:
                return response.status, json.loads(response.read()), response.headers
        except urllib.error.HTTPError as error:
            return error.code, json.loads(error.read()), error.headers

    def test_full_activation_and_proof_flow(self) -> None:
        status, payload, headers = self.request(
            "POST",
            "/register",
            {"name": "Test Client", "email": "client@example.com", "password": "correct-horse"},
        )
        self.assertEqual(status, 201)
        self.assertFalse(payload["user"]["activated"])
        cookie = headers.get("Set-Cookie").split(";", 1)[0]

        status, payload, _ = self.request(
            "POST",
            "/brief",
            {"request": "Prepare me for my next consequential decision", "location": ""},
            cookie,
        )
        self.assertEqual(status, 201)
        self.assertTrue(payload["user"]["activated"])
        self.assertFalse(payload["briefing"]["hermes_used"])

        status, gated, _ = self.request(
            "POST",
            "/brief",
            {"request": "Prepare one more private briefing", "location": ""},
            cookie,
        )
        self.assertEqual(status, 402)
        self.assertEqual(gated["code"], "founding_access_required")

        status, gated, _ = self.request(
            "POST", "/call", {"phone": "+41760000000"}, cookie
        )
        self.assertEqual(status, 403)
        self.assertEqual(gated["code"], "phone_verification_required")

        status, proof, _ = self.request("GET", "/proof")
        self.assertEqual(status, 200)
        self.assertEqual(proof["totals"]["accounts"], 1)
        self.assertEqual(proof["totals"]["activated_signups"], 1)
        self.assertEqual(proof["totals"]["revenue_cents"], 0)

        status, checkout, _ = self.request("POST", "/checkout", {}, cookie)
        self.assertEqual(status, 202)
        self.assertEqual(checkout["status"], "requested")


class OAuthStateTest(unittest.TestCase):
    def test_oauth_state_is_signed_scoped_and_single_use(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            original_db = consierge_server.DB_PATH
            original_secret = consierge_server.APP_SECRET
            try:
                consierge_server.DB_PATH = Path(directory) / "oauth-state.sqlite3"
                consierge_server.APP_SECRET = "oauth-state-test-secret"
                consierge_server.init_db()
                with consierge_server.connect_db() as db:
                    db.execute(
                        "INSERT INTO users(id,email,name,password_hash,password_salt,created_at) "
                        "VALUES(?,?,?,?,?,?)",
                        (
                            "usr_oauth_test",
                            "oauth@example.com",
                            "OAuth Test",
                            "unused",
                            "unused",
                            consierge_server.now_iso(),
                        ),
                    )
                state = consierge_server.sign_oauth_state("usr_oauth_test", "google")
                self.assertIsNone(consierge_server.verify_oauth_state(state, "microsoft"))
                self.assertEqual(
                    consierge_server.verify_oauth_state(state, "google"),
                    "usr_oauth_test",
                )
                self.assertIsNone(consierge_server.verify_oauth_state(state, "google"))
            finally:
                consierge_server.DB_PATH = original_db
                consierge_server.APP_SECRET = original_secret


class StripeMockHandler(BaseHTTPRequestHandler):
    sessions: dict[str, dict] = {}
    prices: dict[str, dict] = {}
    charges: dict[str, dict] = {}
    disputes: dict[str, dict] = {}
    payment_intents: dict[str, dict] = {}
    checkout_requests = 0

    def log_message(self, _format: str, *_args) -> None:
        pass

    def do_GET(self) -> None:
        path = urllib.parse.urlsplit(self.path).path
        object_id = path.rsplit("/", 1)[-1]
        if "/prices/" in path:
            result = self.prices.get(object_id)
        elif "/charges/" in path:
            result = self.charges.get(object_id)
        elif "/disputes/" in path:
            result = self.disputes.get(object_id)
        elif "/payment_intents/" in path:
            result = self.payment_intents.get(object_id)
        else:
            result = self.sessions.get(object_id)
        if not result:
            body = json.dumps({"error": {"message": "not found"}}).encode()
            self.send_response(404)
        else:
            body = json.dumps(result).encode()
            self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self) -> None:
        type(self).checkout_requests += 1
        length = int(self.headers.get("Content-Length", "0"))
        if length:
            self.rfile.read(length)
        body = json.dumps(
            {
                "id": "cs_live_checkout_created",
                "object": "checkout.session",
                "url": "https://checkout.stripe.com/c/pay/test",
            }
        ).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class StripeWebhookTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = tempfile.TemporaryDirectory()
        cls.port = free_port()
        cls.stripe_mock_port = free_port()
        cls.stripe_mock = ThreadingHTTPServer(
            ("127.0.0.1", cls.stripe_mock_port), StripeMockHandler
        )
        cls.stripe_mock_thread = threading.Thread(
            target=cls.stripe_mock.serve_forever, daemon=True
        )
        cls.stripe_mock_thread.start()
        StripeMockHandler.prices["price_consierge_test"] = {
            "id": "price_consierge_test",
            "object": "price",
            "active": True,
            "livemode": True,
            "type": "one_time",
            "currency": "eur",
            "unit_amount": 4900,
            "lookup_key": "consierge_founding_access_eur_4900",
            "metadata": {
                "app": "consierge",
                "offer_id": "founding_access_90_day",
            },
            "product": {
                "id": "prod_consierge_test",
                "object": "product",
                "active": True,
                "metadata": {"app": "consierge"},
            },
        }
        cls.webhook_secret = "whsec_consierge_test_only"
        env = os.environ.copy()
        env.update(
            {
                "CONSIERGE_PORT": str(cls.port),
                "CONSIERGE_DB": str(Path(cls.tmp.name) / "stripe-test.sqlite3"),
                "CONSIERGE_APP_SECRET": "stripe-test-secret-only",
                "HERMES_API_KEY": "",
                "COMPOSIO_API_KEY": "",
                "STRIPE_SECRET_KEY": "sk_live_not-a-real-key",
                "STRIPE_API_BASE_URL": f"http://127.0.0.1:{cls.stripe_mock_port}/v1",
                "STRIPE_WEBHOOK_SECRET": cls.webhook_secret,
                "STRIPE_PRODUCT_ID": "prod_consierge_test",
                "STRIPE_PRICE_ID": "price_consierge_test",
                "STRIPE_LIVE_MODE_REQUIRED": "true",
            }
        )
        cls.process = subprocess.Popen(
            ["python3", str(ROOT / "server.py")],
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=None,
        )
        for _ in range(50):
            try:
                cls.request_json("GET", "/health")
                break
            except Exception:
                time.sleep(0.1)
        else:
            raise RuntimeError("Stripe test API did not start")

    @classmethod
    def tearDownClass(cls) -> None:
        cls.process.terminate()
        cls.process.wait(timeout=5)
        cls.stripe_mock.shutdown()
        cls.stripe_mock.server_close()
        cls.stripe_mock_thread.join(timeout=5)
        cls.tmp.cleanup()

    @classmethod
    def request_json(cls, method: str, path: str, body=None, cookie: str | None = None):
        data = json.dumps(body).encode() if body is not None else None
        headers = {"Content-Type": "application/json"}
        if cookie:
            headers["Cookie"] = cookie
        req = urllib.request.Request(
            f"http://127.0.0.1:{cls.port}{path}", data=data, headers=headers, method=method
        )
        try:
            with urllib.request.urlopen(req, timeout=10) as response:
                return response.status, json.loads(response.read()), response.headers
        except urllib.error.HTTPError as error:
            return error.code, json.loads(error.read()), error.headers

    @classmethod
    def send_stripe_event(cls, event: dict, *, valid_signature: bool = True):
        raw = json.dumps(event, separators=(",", ":")).encode()
        timestamp = int(time.time())
        digest = hmac.new(
            cls.webhook_secret.encode(),
            f"{timestamp}.".encode() + raw,
            hashlib.sha256,
        ).hexdigest()
        if not valid_signature:
            digest = "0" * 64
        req = urllib.request.Request(
            f"http://127.0.0.1:{cls.port}/stripe/webhook",
            data=raw,
            headers={
                "Content-Type": "application/json",
                "Stripe-Signature": f"t={timestamp},v1={digest}",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=10) as response:
                return response.status, json.loads(response.read())
        except urllib.error.HTTPError as error:
            return error.code, json.loads(error.read())

    def test_catalog_mismatch_never_creates_checkout(self) -> None:
        status, _, headers = self.request_json(
            "POST",
            "/register",
            {"name": "Catalog Test", "email": "catalog@example.com", "password": "correct-horse"},
        )
        self.assertEqual(status, 201)
        cookie = headers.get("Set-Cookie").split(";", 1)[0]
        original = StripeMockHandler.prices["price_consierge_test"]
        requests_before = StripeMockHandler.checkout_requests
        StripeMockHandler.prices["price_consierge_test"] = {
            **original,
            "unit_amount": 5000,
        }
        try:
            status, response, _ = self.request_json(
                "POST", "/checkout", {}, cookie
            )
        finally:
            StripeMockHandler.prices["price_consierge_test"] = original
        self.assertEqual(status, 503)
        self.assertIn("catalog", response["error"])
        self.assertEqual(StripeMockHandler.checkout_requests, requests_before)

    def test_signed_live_payment_is_recorded_once(self) -> None:
        status, payload, headers = self.request_json(
            "POST",
            "/register",
            {"name": "Stripe Client", "email": "stripe@example.com", "password": "correct-horse"},
        )
        self.assertEqual(status, 201)
        user_id = payload["user"]["id"]
        cookie = headers.get("Set-Cookie").split(";", 1)[0]
        status, _, _ = self.request_json(
            "POST",
            "/brief",
            {"request": "Prepare my first situational briefing", "location": ""},
            cookie,
        )
        self.assertEqual(status, 201)
        session = {
            "id": "cs_live_consierge_webhook_test",
            "object": "checkout.session",
            "mode": "payment",
            "status": "complete",
            "livemode": True,
            "payment_status": "paid",
            "client_reference_id": user_id,
            "amount_total": 4900,
            "currency": "eur",
            "customer": "cus_consierge_test",
            "payment_intent": "pi_consierge_test",
            "metadata": {
                "app": "consierge",
                "user_id": user_id,
                "offer_id": "founding_access_90_day",
                "price_id": "price_consierge_test",
            },
            "line_items": {
                "data": [
                    {
                        "quantity": 1,
                        "amount_total": 4900,
                        "price": {
                            "id": "price_consierge_test",
                            "currency": "eur",
                            "unit_amount": 4900,
                            "type": "one_time",
                            "lookup_key": "consierge_founding_access_eur_4900",
                            "metadata": {
                                "app": "consierge",
                                "offer_id": "founding_access_90_day",
                            },
                            "product": {"id": "prod_consierge_test"},
                        },
                    }
                ],
                "has_more": False,
            },
        }
        StripeMockHandler.sessions[session["id"]] = session
        event = {
            "id": "evt_consierge_webhook_test",
            "type": "checkout.session.completed",
            "data": {
                "object": {
                    "id": session["id"],
                    "object": "checkout.session",
                    "metadata": session["metadata"],
                }
            },
        }

        status, response = self.send_stripe_event(event)
        self.assertEqual(status, 200)
        self.assertTrue(response["paid"])
        self.assertTrue(response["recorded"])

        status, duplicate = self.send_stripe_event(event)
        self.assertEqual(status, 200)
        self.assertTrue(duplicate["duplicate"])

        status, proof, _ = self.request_json("GET", "/proof")
        self.assertEqual(status, 200)
        self.assertEqual(proof["totals"]["payments"], 1)
        self.assertEqual(proof["totals"]["revenue_cents"], 4900)
        self.assertEqual(proof["totals"]["active_founding_access"], 1)
        status, me, _ = self.request_json("GET", "/me", cookie=cookie)
        self.assertEqual(status, 200)
        self.assertEqual(me["user"]["founding_access"]["status"], "active")
        self.assertTrue(me["user"]["founding_access"]["ends_at"])
        status, _, _ = self.request_json(
            "POST",
            "/brief",
            {"request": "Prepare my paid follow-up briefing", "location": ""},
            cookie,
        )
        self.assertEqual(status, 201)

        refund_event = {
            "id": "evt_consierge_refund_test",
            "type": "charge.refunded",
            "data": {
                "object": {
                    "id": "ch_consierge_refund_test",
                    "object": "charge",
                    "livemode": True,
                    "payment_intent": "pi_consierge_test",
                    "amount_refunded": 4900,
                    "currency": "eur",
                }
            },
        }
        StripeMockHandler.charges["ch_consierge_refund_test"] = refund_event[
            "data"
        ]["object"]
        status, response = self.send_stripe_event(refund_event)
        self.assertEqual(status, 200)
        self.assertEqual(response["status"], "refunded")
        status, proof, _ = self.request_json("GET", "/proof")
        self.assertEqual(status, 200)
        self.assertEqual(proof["totals"]["payments"], 0)
        self.assertEqual(proof["totals"]["revenue_cents"], 0)
        self.assertEqual(proof["totals"]["active_founding_access"], 0)
        status, me, _ = self.request_json("GET", "/me", cookie=cookie)
        self.assertEqual(status, 200)
        self.assertEqual(me["user"]["founding_access"]["status"], "revoked")
        status, gated, _ = self.request_json(
            "POST",
            "/brief",
            {"request": "This briefing should now be gated", "location": ""},
            cookie,
        )
        self.assertEqual(status, 402)
        self.assertEqual(gated["code"], "founding_access_required")

    def test_invalid_signature_and_test_mode_are_rejected(self) -> None:
        invalid_event = {"id": "evt_invalid_signature", "type": "ping", "data": {"object": {}}}
        status, _ = self.send_stripe_event(invalid_event, valid_signature=False)
        self.assertEqual(status, 401)

        status, payload, _ = self.request_json(
            "POST",
            "/register",
            {"name": "Test Mode", "email": "testmode@example.com", "password": "correct-horse"},
        )
        self.assertEqual(status, 201)
        user_id = payload["user"]["id"]
        session = {
            "id": "cs_test_consierge_rejected",
            "object": "checkout.session",
            "mode": "payment",
            "status": "complete",
            "livemode": False,
            "payment_status": "paid",
            "client_reference_id": user_id,
            "amount_total": 4900,
            "currency": "eur",
            "customer": "cus_test_consierge",
            "payment_intent": "pi_test_consierge",
            "metadata": {
                "app": "consierge",
                "user_id": user_id,
                "offer_id": "founding_access_90_day",
                "price_id": "price_consierge_test",
            },
            "line_items": {
                "data": [
                    {
                        "quantity": 1,
                        "amount_total": 4900,
                        "price": {
                            "id": "price_consierge_test",
                            "currency": "eur",
                            "unit_amount": 4900,
                            "type": "one_time",
                            "lookup_key": "consierge_founding_access_eur_4900",
                            "metadata": {
                                "app": "consierge",
                                "offer_id": "founding_access_90_day",
                            },
                            "product": {"id": "prod_consierge_test"},
                        },
                    }
                ],
                "has_more": False,
            },
        }
        StripeMockHandler.sessions[session["id"]] = session
        event = {
            "id": "evt_consierge_testmode",
            "type": "checkout.session.completed",
            "data": {
                "object": {
                    "id": session["id"],
                    "object": "checkout.session",
                    "metadata": session["metadata"],
                }
            },
        }
        status, response = self.send_stripe_event(event)
        self.assertEqual(status, 422)
        self.assertIn("did not match", response["error"])

    def test_refund_before_checkout_fulfillment_is_retried(self) -> None:
        status, payload, _ = self.request_json(
            "POST",
            "/register",
            {"name": "Order Test", "email": "order@example.com", "password": "correct-horse"},
        )
        self.assertEqual(status, 201)
        user_id = payload["user"]["id"]
        payment_intent_id = "pi_consierge_order_test"
        charge_id = "ch_consierge_order_test"
        StripeMockHandler.payment_intents[payment_intent_id] = {
            "id": payment_intent_id,
            "object": "payment_intent",
            "metadata": {
                "app": "consierge",
                "offer_id": "founding_access_90_day",
                "user_id": user_id,
            },
        }
        charge = {
            "id": charge_id,
            "object": "charge",
            "livemode": True,
            "payment_intent": payment_intent_id,
            "amount_refunded": 4900,
            "currency": "eur",
        }
        StripeMockHandler.charges[charge_id] = charge
        refund_event = {
            "id": "evt_consierge_order_refund",
            "type": "charge.refunded",
            "data": {"object": charge},
        }
        status, _ = self.send_stripe_event(refund_event)
        self.assertEqual(status, 409)

        session = {
            "id": "cs_live_consierge_order_test",
            "object": "checkout.session",
            "mode": "payment",
            "status": "complete",
            "livemode": True,
            "payment_status": "paid",
            "client_reference_id": user_id,
            "amount_total": 4900,
            "currency": "eur",
            "customer": "cus_consierge_order_test",
            "payment_intent": payment_intent_id,
            "metadata": {
                "app": "consierge",
                "user_id": user_id,
                "offer_id": "founding_access_90_day",
                "price_id": "price_consierge_test",
            },
            "line_items": {
                "data": [
                    {
                        "quantity": 1,
                        "amount_total": 4900,
                        "price": {
                            "id": "price_consierge_test",
                            "currency": "eur",
                            "unit_amount": 4900,
                            "type": "one_time",
                            "lookup_key": "consierge_founding_access_eur_4900",
                            "metadata": {
                                "app": "consierge",
                                "offer_id": "founding_access_90_day",
                            },
                            "product": {"id": "prod_consierge_test"},
                        },
                    }
                ],
                "has_more": False,
            },
        }
        StripeMockHandler.sessions[session["id"]] = session
        checkout_event = {
            "id": "evt_consierge_order_checkout",
            "type": "checkout.session.completed",
            "data": {
                "object": {
                    "id": session["id"],
                    "object": "checkout.session",
                    "metadata": session["metadata"],
                }
            },
        }
        status, response = self.send_stripe_event(checkout_event)
        self.assertEqual(status, 200)
        self.assertTrue(response["paid"])
        status, response = self.send_stripe_event(refund_event)
        self.assertEqual(status, 200)
        self.assertEqual(response["status"], "refunded")


class TwilioVoiceTest(unittest.TestCase):
    auth_token = "twilio-test-auth-token-only"
    public_base = "https://consierge.test/consierge/"

    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = tempfile.TemporaryDirectory()
        cls.port = free_port()
        env = os.environ.copy()
        env.update(
            {
                "CONSIERGE_PORT": str(cls.port),
                "CONSIERGE_DB": str(Path(cls.tmp.name) / "twilio-test.sqlite3"),
                "CONSIERGE_APP_SECRET": "twilio-test-secret-only",
                "CONSIERGE_PUBLIC_BASE_URL": cls.public_base,
                "HERMES_API_KEY": "",
                "COMPOSIO_API_KEY": "",
                "STRIPE_SECRET_KEY": "",
                "TWILIO_ACCOUNT_SID": "ACtestonly",
                "TWILIO_AUTH_TOKEN": cls.auth_token,
                "TWILIO_PHONE_NUMBER": "+13500000000",
            }
        )
        cls.process = subprocess.Popen(
            ["python3", str(ROOT / "server.py")],
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=None,
        )
        for _ in range(50):
            try:
                cls.request_json("GET", "/health")
                break
            except Exception:
                time.sleep(0.1)
        else:
            raise RuntimeError("Twilio test API did not start")

    @classmethod
    def tearDownClass(cls) -> None:
        cls.process.terminate()
        cls.process.wait(timeout=5)
        cls.tmp.cleanup()

    @classmethod
    def request_json(cls, method: str, path: str, body=None, cookie: str | None = None):
        data = json.dumps(body).encode() if body is not None else None
        headers = {"Content-Type": "application/json"}
        if cookie:
            headers["Cookie"] = cookie
        req = urllib.request.Request(
            f"http://127.0.0.1:{cls.port}{path}", data=data, headers=headers, method=method
        )
        try:
            with urllib.request.urlopen(req, timeout=10) as response:
                return response.status, json.loads(response.read()), response.headers
        except urllib.error.HTTPError as error:
            return error.code, json.loads(error.read()), error.headers

    @classmethod
    def send_twilio_form(cls, path: str, form: dict, *, valid_signature: bool = True):
        params = sorted(form.items())
        payload = cls.public_base + "api" + path + "".join(k + v for k, v in params)
        import base64 as b64

        digest = b64.b64encode(
            hmac.new(cls.auth_token.encode(), payload.encode(), hashlib.sha1).digest()
        ).decode()
        if not valid_signature:
            digest = "invalid-signature"
        req = urllib.request.Request(
            f"http://127.0.0.1:{cls.port}{path}",
            data=urllib.parse.urlencode(form).encode(),
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "X-Twilio-Signature": digest,
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=10) as response:
                return response.status, response.read().decode()
        except urllib.error.HTTPError as error:
            return error.code, error.read().decode()

    def test_signature_and_caller_gating(self) -> None:
        form = {
            "CallSid": "CAtest0000000000000000000000000000",
            "To": "+41760000001",
            "From": "+13500000000",
        }
        status, body = self.send_twilio_form("/twilio/voice", form, valid_signature=False)
        self.assertEqual(status, 401)

        status, body = self.send_twilio_form("/twilio/voice", form)
        self.assertEqual(status, 200)
        self.assertIn("does not recognize the caller", body)
        self.assertIn("<Hangup/>", body)

    def test_recognized_caller_gets_gathered_briefing_loop(self) -> None:
        status, _, headers = self.request_json(
            "POST",
            "/register",
            {
                "name": "Twilio Tester",
                "email": "twilio-tester@consierge.test",
                "password": "long-enough-password",
                "phone": "+41760000002",
            },
        )
        self.assertEqual(status, 201)
        cookie = headers.get("Set-Cookie").split(";", 1)[0]
        status, _, _ = self.request_json(
            "POST",
            "/brief",
            {"request": "Prepare my situational phone briefing", "location": ""},
            cookie,
        )
        self.assertEqual(status, 201)

        import sqlite3

        now = time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime())
        later = time.strftime(
            "%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(time.time() + 90 * 86400)
        )
        with sqlite3.connect(Path(self.tmp.name) / "twilio-test.sqlite3") as db:
            user_id = db.execute(
                "SELECT id FROM users WHERE email='twilio-tester@consierge.test'"
            ).fetchone()[0]
            db.execute(
                "UPDATE users SET phone_verified_at=? WHERE id=?", (now, user_id)
            )
            db.execute(
                "INSERT INTO entitlements("
                "user_id,offer_id,source_payment_reference,status,starts_at,ends_at,"
                "created_at,updated_at) VALUES(?,?,?,?,?,?,?,?)",
                (
                    user_id,
                    "founding_access_90_day",
                    "cs_test_twilio_entitlement",
                    "active",
                    now,
                    later,
                    now,
                    now,
                ),
            )

        form = {
            "CallSid": "CAtest0000000000000000000000000001",
            "To": "+41760000002",
            "From": "+13500000000",
        }
        status, body = self.send_twilio_form("/twilio/voice", form)
        self.assertEqual(status, 200)
        self.assertIn("it's Consierge", body)
        self.assertIn("<Gather", body)
        self.assertIn("api/twilio/turn", body)

        turn = dict(form, SpeechResult="What matters most this afternoon?")
        status, body = self.send_twilio_form("/twilio/turn", turn)
        self.assertEqual(status, 200)
        self.assertIn("<Gather", body)
        self.assertIn("decision-ready", body)

        status, calls, _ = self.request_json("GET", "/calls", cookie=cookie)
        self.assertEqual(status, 200)
        self.assertEqual(calls["total_calls"], 1)
        spoken = [t for t in calls["turns"] if t["you"] != "(call opened)"]
        self.assertEqual(spoken[0]["you"], "What matters most this afternoon?")
        self.assertIn("decision-ready", spoken[0]["consierge"])


if __name__ == "__main__":
    unittest.main()
