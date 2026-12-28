from __future__ import annotations

import http.client
import json
import os
import sqlite3
import sys
import tempfile
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))

import mono_flow_core as core  # noqa: E402


class MobileServerTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.root = Path(cls.tmp.name)
        cls.root.joinpath("vapid.json").write_text(
            json.dumps({"private_key": "test", "public_key": "BTestPublicKey"}),
            encoding="utf-8",
        )
        os.environ["MONO_FLOW_DB"] = str(cls.root / "flow.db")
        os.environ["MONO_FLOW_LIB"] = str(ROOT / "lib")
        # Own profile root with one real session: the session check reads the
        # ledger, never the author's live one.
        os.environ["MONO_FLOW_PROFILES_ROOT"] = str(cls.root / "profiles")
        os.environ["HERMES_SESSION_PROFILE"] = "agent"
        os.environ["HERMES_SESSION_ID"] = "test-session"
        os.environ["HERMES_SESSION_SOURCE"] = "test"
        state_db = cls.root / "profiles" / "agent" / "state.db"
        state_db.parent.mkdir(parents=True)
        conn = sqlite3.connect(state_db)
        conn.execute(
            "CREATE TABLE sessions (id TEXT PRIMARY KEY, source TEXT NOT NULL DEFAULT '',"
            " started_at REAL NOT NULL DEFAULT 0, ended_at REAL)"
        )
        conn.execute(
            "INSERT INTO sessions(id, source, started_at) VALUES('test-session', 'test', 0)"
        )
        conn.commit()
        conn.close()
        sys.path.insert(0, str(ROOT / "mobile"))
        import server  # noqa: E402

        cls.server = server
        cls.httpd = server.Server(("127.0.0.1", 0), server.Handler)
        cls.port = cls.httpd.server_address[1]
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()
        cls.token = server.ensure_token()
        cls.card, _ = core.create_card(
            {
                "question": "Mobile test?",
                "options": ["Yes", "No"],
                "recommended": "Yes",
                "recommendation_reason": "Test.",
                "context": "The mobile test's background: the card must carry what the user needs to answer.",
                "profile": "agent",
                "agent": "agent",
                "session_id": "test-session",
                "source": "test",
            }
        )

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.tmp.cleanup()
        for key in (
            "MONO_FLOW_DB",
            "MONO_FLOW_PROFILES_ROOT",
            "HERMES_SESSION_PROFILE",
            "HERMES_SESSION_ID",
            "HERMES_SESSION_SOURCE",
        ):
            os.environ.pop(key, None)

    def request(self, method, path, body=None, cookie=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        headers = {}
        if cookie:
            headers["Cookie"] = cookie
        if body is not None:
            headers["Content-Type"] = "application/json"
        conn.request(method, path, body=body, headers=headers)
        response = conn.getresponse()
        data = response.read()
        conn.close()
        return response, data

    def test_health_needs_no_auth(self):
        response, data = self.request("GET", "/health")
        self.assertEqual(response.status, 200)
        self.assertEqual(json.loads(data)["service"], "mono-flow-mobile")

    def test_manifest_and_home_screen_icons(self):
        response, data = self.request("GET", "/manifest.json")
        self.assertEqual(response.status, 200)
        manifest = json.loads(data)
        sizes = {icon["sizes"] for icon in manifest["icons"]}
        self.assertIn("192x192", sizes)
        self.assertIn("512x512", sizes)
        response, data = self.request("GET", "/icon-180.png")
        self.assertEqual(response.status, 200)
        self.assertEqual(response.getheader("Content-Type"), "image/png")
        self.assertGreater(len(data), 1000)

    def test_login_form_accepts_the_token_without_putting_it_in_the_url(self):
        response, data = self.request("GET", "/")
        self.assertEqual(response.status, 401)
        self.assertIn(b'action="/login"', data)
        self.assertIn(b'name="t"', data)
        response, _ = self.request(
            "POST", "/login", body=json.dumps({"t": self.token}).encode()
        )
        self.assertEqual(response.status, 303)
        self.assertIn("mono_flow_mobile=", response.getheader("Set-Cookie") or "")

    def test_service_worker_is_served_at_root_scope(self):
        response, data = self.request("GET", "/sw.js")
        self.assertEqual(response.status, 200)
        self.assertIn("javascript", response.getheader("Content-Type") or "")
        self.assertEqual(response.getheader("Service-Worker-Allowed"), "/")
        self.assertIn(b"showNotification", data)

    def test_push_public_key_requires_auth_and_returns_the_key(self):
        response, _ = self.request("GET", "/api/push/public-key")
        self.assertEqual(response.status, 401)
        response, data = self.request(
            "GET", "/api/push/public-key", cookie=f"mono_flow_mobile={self.token}"
        )
        self.assertEqual(response.status, 200)
        self.assertEqual(json.loads(data)["key"], "BTestPublicKey")

    def test_push_subscribe_status_and_unsubscribe(self):
        endpoint = "https://push.example.test/subscription/1"
        body = json.dumps(
            {"endpoint": endpoint, "keys": {"p256dh": "public-key", "auth": "auth-secret"}}
        ).encode()
        response, data = self.request(
            "POST",
            "/api/push/subscribe",
            body=body,
            cookie=f"mono_flow_mobile={self.token}",
        )
        self.assertEqual(response.status, 200)
        self.assertEqual(json.loads(data)["subscriptions"], 1)

        response, data = self.request(
            "GET", "/api/push/status", cookie=f"mono_flow_mobile={self.token}"
        )
        self.assertEqual(response.status, 200)
        status = json.loads(data)
        self.assertEqual(status["subscriptions"], 1)
        self.assertFalse(status["available"])

        response, data = self.request(
            "POST",
            "/api/push/unsubscribe",
            body=json.dumps({"endpoint": endpoint}).encode(),
            cookie=f"mono_flow_mobile={self.token}",
        )
        self.assertEqual(response.status, 200)
        self.assertEqual(json.loads(data)["subscriptions"], 0)

    def test_card_permalink_requires_auth_and_serves_the_shell(self):
        path = f"/card/{self.card['id']}"
        response, data = self.request("GET", path)
        self.assertEqual(response.status, 401)
        self.assertIn(b'action="/login"', data)
        response, data = self.request(
            "GET", path, cookie=f"mono_flow_mobile={self.token}"
        )
        self.assertEqual(response.status, 200)
        self.assertIn(b'id="ctx"', data)
        self.assertIn(b"data-ctx-action=\"window\"", data)
        response, _ = self.request("GET", f"{path}?t={self.token}")
        self.assertEqual(response.status, 303)
        self.assertEqual(response.getheader("Location"), path)

    def test_root_and_api_require_token(self):
        response, _ = self.request("GET", "/")
        self.assertEqual(response.status, 401)
        response, _ = self.request("GET", "/api/flow")
        self.assertEqual(response.status, 401)

    def test_token_sets_cookie_and_flow_works(self):
        response, _ = self.request("GET", f"/?t={self.token}")
        self.assertEqual(response.status, 303)
        cookie = response.getheader("Set-Cookie").split(";")[0]
        self.assertTrue(cookie.startswith("mono_flow_mobile="))
        core.create_card(
            {
                "question": "Flow test?",
                "options": ["Yes", "No"],
                "recommended": "Yes",
                "recommendation_reason": "Test.",
                "context": "The flow test's background: the card must carry what the user needs to answer.",
                "profile": "agent",
                "agent": "agent",
                "session_id": "test-session",
                "source": "test",
            }
        )
        response, data = self.request("GET", "/api/flow", cookie=cookie)
        self.assertEqual(response.status, 200)
        payload = json.loads(data)
        questions = [card["question"] for card in payload["open"]]
        self.assertIn("Flow test?", questions)

    def test_answer_through_mobile_api(self):
        body = json.dumps(
            {"id": self.card["id"], "choice": "Yes", "text": "Mobile answer"}
        ).encode()
        response, data = self.request(
            "POST",
            "/api/answer",
            body=body,
            cookie=f"mono_flow_mobile={self.token}",
        )
        self.assertEqual(response.status, 200)
        card = json.loads(data)["card"]
        self.assertEqual(card["status"], "answered")
        self.assertEqual(card["answer_choice"], "Yes")
        self.assertEqual(card["answer"], "Mobile answer")
        self.assertEqual(card["answered_via"], "mobile")

    def test_mobile_string_false_is_not_recovery_consent(self):
        body = json.dumps(
            {"id": self.card["id"], "choice": "Yes", "allow_recovery": "false"}
        ).encode()
        response, data = self.request(
            "POST",
            "/api/answer",
            body=body,
            cookie=f"mono_flow_mobile={self.token}",
        )
        self.assertEqual(response.status, 200)
        card = json.loads(data)["card"]
        self.assertEqual(card["consent_recovery"], 0)
        self.assertEqual(card["consent_recovery_via"], "")
        self.assertEqual(card["answered_via"], "mobile")

    def _login_set_cookie(self, headers: dict[str, str]) -> str:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        request_headers = {"Content-Type": "application/json", **headers}
        conn.request(
            "POST",
            "/login",
            body=json.dumps({"t": self.token}).encode(),
            headers=request_headers,
        )
        response = conn.getresponse()
        response.read()
        conn.close()
        return response.getheader("Set-Cookie") or ""

    def test_secure_cookie_follows_forwarded_proto_and_host_suffix(self):
        self.assertNotIn("Secure", self._login_set_cookie({}))
        self.assertIn("Secure", self._login_set_cookie({"X-Forwarded-Proto": "https"}))
        self.assertIn("Secure", self._login_set_cookie({"X-Forwarded-Proto": "https, http"}))
        # A proxy passes the public port in Host; the suffix must match without it.
        os.environ["MONO_FLOW_HTTPS_HOST_SUFFIXES"] = "example.test"
        try:
            self.assertIn("Secure", self._login_set_cookie({"Host": "flow.example.test:8953"}))
            self.assertNotIn(
                "Secure", self._login_set_cookie({"Host": "flow.notexample.test:8953"})
            )
        finally:
            os.environ.pop("MONO_FLOW_HTTPS_HOST_SUFFIXES", None)
        self.assertNotIn("Secure", self._login_set_cookie({"Host": "flow.example.test:8953"}))


if __name__ == "__main__":
    unittest.main()
