from __future__ import annotations

import json
import os
import socket
import subprocess
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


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

        status, proof, _ = self.request("GET", "/proof")
        self.assertEqual(status, 200)
        self.assertEqual(proof["totals"]["accounts"], 1)
        self.assertEqual(proof["totals"]["activated_signups"], 1)
        self.assertEqual(proof["totals"]["revenue_cents"], 0)

        status, checkout, _ = self.request("POST", "/checkout", {}, cookie)
        self.assertEqual(status, 503)
        self.assertEqual(checkout["code"], "checkout_setup_required")


if __name__ == "__main__":
    unittest.main()
