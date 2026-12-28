from __future__ import annotations

import importlib.util
import os
import sqlite3
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
MODULE_PATH = ROOT / "dashboard" / "plugin_api.py"
sys.path.insert(0, str(ROOT / "lib"))

SESSION_FULL = "local-" + "0f1e2d3c4b5a69788796a5b4c3d2e1f0" + "0123456789abcdef0123456789abcdef"


def write_session_ledger(path: Path, session_ids) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE IF NOT EXISTS sessions (\n"
        "  id TEXT PRIMARY KEY, source TEXT NOT NULL DEFAULT '',\n"
        "  started_at REAL NOT NULL DEFAULT 0, ended_at REAL)\n"
    )
    for session_id in session_ids:
        conn.execute(
            "INSERT OR REPLACE INTO sessions(id, source, started_at) VALUES(?,?,?)",
            (session_id, "api_server", time.time()),
        )
    conn.commit()
    conn.close()
    return path


class HTTPException(Exception):
    def __init__(self, status_code: int, detail: str):
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


class APIRouter:
    def __init__(self):
        self.routes = {}

    def _route(self, method):
        def decorator(path):
            def register(function):
                self.routes[(method, path)] = function
                return function

            return register

        return decorator

    def get(self, path):
        return self._route("GET")(path)

    def post(self, path):
        return self._route("POST")(path)


def load_api():
    fastapi = types.ModuleType("fastapi")
    fastapi.APIRouter = APIRouter
    fastapi.HTTPException = HTTPException
    sys.modules["fastapi"] = fastapi
    spec = importlib.util.spec_from_file_location("mono_flow_plugin_api_test", MODULE_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class PluginApiTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["MONO_FLOW_DB"] = str(Path(self.tmp.name) / "flow.db")
        os.environ["MONO_FLOW_PROFILES_ROOT"] = str(Path(self.tmp.name) / "profiles")
        os.environ["MONO_FLOW_DISABLE_DELIVERY"] = "1"
        os.environ["HERMES_HOME"] = str(ROOT)
        os.environ["HERMES_SESSION_PROFILE"] = "agent"
        os.environ["HERMES_SESSION_ID"] = "session-api-1"
        write_session_ledger(
            Path(self.tmp.name) / "profiles" / "agent" / "state.db",
            ["session-api-1", SESSION_FULL],
        )
        self.api = load_api()
        self.core = self.api.core

    def tearDown(self):
        self.tmp.cleanup()
        for key in ("MONO_FLOW_DB", "MONO_FLOW_PROFILES_ROOT", "MONO_FLOW_DISABLE_DELIVERY", "HERMES_HOME", "HERMES_SESSION_PROFILE", "HERMES_SESSION_ID"):
            os.environ.pop(key, None)

    def make_payload(self, **overrides):
        payload = {
            "question": "Publish?",
            "options": ["Yes", "No"],
            "recommended": "Yes",
            "recommendation_reason": "Ready.",
            "context": "The publishing question's background: the file is reviewed and only waiting for the go-ahead.",
        }
        payload.update(overrides)
        return payload

    def make_card(self, **overrides):
        card, _ = self.core.create_card(self.make_payload(**overrides))
        return card

    def test_routes_are_registered(self):
        self.assertIn(("GET", "/health"), self.api.router.routes)
        self.assertIn(("GET", "/flow"), self.api.router.routes)
        self.assertIn(("POST", "/cards/{card_id}/answer"), self.api.router.routes)

    def test_health_is_bounded_and_reports_the_store(self):
        health = self.api.health()
        self.assertTrue(health["ok"])
        self.assertEqual(health["plugin"], "mono-flow")
        self.assertEqual(health["database"], "ok")
        self.assertNotIn("path", health)

    def test_flow_and_answer_roundtrip(self):
        card = self.make_card()
        flow = self.api.get_flow()
        self.assertEqual(flow["counts"]["open"], 1)
        self.assertEqual(flow["open"][0]["id"], card["id"])
        result = self.api.post_answer(card["id"], {"choice": "Yes", "text": "run"})
        self.assertEqual(result["card"]["status"], "answered")
        self.assertEqual(result["card"]["delivery_state"], "pending")
        self.assertEqual(self.api.get_flow()["counts"]["open"], 0)

    def test_invalid_choice_is_rejected(self):
        card = self.make_card()
        with self.assertRaises(HTTPException) as caught:
            self.api.post_answer(card["id"], {"choice": "Maybe"})
        self.assertEqual(caught.exception.status_code, 400)

    def test_post_cards_refuses_a_truncated_session_id(self):
        """The dashboard route obeys the same session gate as the CLI."""
        truncated = SESSION_FULL[: len("local-") + 6]
        saved = os.environ.pop("HERMES_SESSION_ID", "")
        try:
            with self.assertRaises(HTTPException) as caught:
                self.api.post_card(self.make_payload(session_id=truncated))
        finally:
            os.environ["HERMES_SESSION_ID"] = saved
        self.assertEqual(caught.exception.status_code, 400)
        self.assertIn("truncated", caught.exception.detail)
        self.assertEqual(self.api.get_cards("all"), [])

    def test_post_cards_accepts_a_verified_session_id(self):
        saved = os.environ["HERMES_SESSION_ID"]
        os.environ["HERMES_SESSION_ID"] = SESSION_FULL
        try:
            result = self.api.post_card(self.make_payload(session_id=SESSION_FULL))
        finally:
            os.environ["HERMES_SESSION_ID"] = saved
        self.assertTrue(result["created"])
        self.assertEqual(result["card"]["session_id"], SESSION_FULL)
        self.assertEqual(result["card"]["session_verified"], 1)

    def test_health_reports_the_active_profile(self):
        self.assertEqual(self.api.health()["profile"], "agent")
        self.assertTrue(self.api.health()["profile_scoped"])

    def test_answer_carries_recovery_consent_to_the_store(self):
        card = self.make_card()
        result = self.api.post_answer(card["id"], {"choice": "Yes", "allow_recovery": True})
        self.assertEqual(result["card"]["consent_recovery"], 1)
        self.assertEqual(result["card"]["answered_profile"], "agent")
        plain = self.make_card(question="Another question here?")
        answered = self.api.post_answer(plain["id"], {"choice": "Yes"})
        self.assertEqual(answered["card"]["consent_recovery"], 0)

    def test_answer_does_not_read_a_string_as_recovery_consent(self):
        card = self.make_card()
        result = self.api.post_answer(
            card["id"], {"choice": "Yes", "allow_recovery": "false"}
        )
        self.assertEqual(result["card"]["consent_recovery"], 0)
        self.assertEqual(result["card"]["consent_recovery_via"], "")
        self.assertEqual(result["card"]["answered_via"], "desktop")

    def test_close_route_closes_an_undeliverable_card(self):
        card = self.make_card()
        self.core.answer_card(card["id"], choice="Yes")
        self.core.mark_undeliverable([card["id"]], "session_read_only — the target session has ended")
        self.assertEqual(
            [item["id"] for item in self.api.get_audit()["delivery_undeliverable"]], [card["id"]]
        )
        result = self.api.post_close(
            card["id"], {"reason": "The session ended before the answer; verified in state.db."}
        )
        self.assertTrue(result["card"]["closed"])
        self.assertEqual(result["card"]["answer"], "Yes")
        self.assertEqual(self.api.get_audit()["delivery_undeliverable"], [])

    def test_close_route_needs_a_reason(self):
        card = self.make_card()
        self.core.answer_card(card["id"], choice="Yes")
        with self.assertRaises(HTTPException) as caught:
            self.api.post_close(card["id"], {})
        self.assertEqual(caught.exception.status_code, 400)

    def test_prompt_carries_question_and_answer(self):
        card = self.make_card()
        answered = self.core.answer_card(card["id"], choice="Yes")
        prompt = self.api._prompt([answered])
        self.assertIn("[mono-flow]", prompt)
        self.assertIn("Publish?", prompt)
        self.assertIn("Selected option: Yes", prompt)
        self.assertIn("Do not create a new card", prompt)

    def _stubbed_delivery(self, rc, tail):
        mock.patch.object(
            self.api.delivery, "_ws_deliver",
            lambda profile, session_id, prompt, allow_recovery=False: (rc, tail),
        ).start()
        self.addCleanup(mock.patch.stopall)

    def test_read_only_session_is_terminal_undeliverable(self):
        card = self.make_card()
        self.core.answer_card(card["id"], choice="Yes")
        self._stubbed_delivery(1, "refused: session_read_only data={'reason': 'session_read_only'}")
        handled = self.api._deliver_once()
        self.assertEqual(handled, 1)
        state = self.core.get_card(card["id"])
        self.assertEqual(state["delivery_state"], "undeliverable")
        self.assertIsNone(state["next_attempt_at"])
        self.assertEqual(state["delivery_attempts"], 0)
        # One terminal classification is final: no new claim, no new attempt.
        self.assertEqual(self.api._deliver_once(), 0)
        self.assertEqual(self.core.get_card(card["id"])["delivery_state"], "undeliverable")

    def test_a_successful_submit_is_an_admission_not_a_receipt(self):
        card = self.make_card()
        self.core.answer_card(card["id"], choice="Yes")
        self._stubbed_delivery(0, "admitted status=queued via=dashboard port=9119")
        self.assertEqual(self.api._deliver_once(), 1)
        state = self.core.get_card(card["id"])
        self.assertEqual(state["delivery_state"], "admitted")
        self.assertEqual(state["delivery_attempts"], 0)

    def test_an_unknown_outcome_is_recorded_and_never_retried(self):
        card = self.make_card()
        self.core.answer_card(card["id"], choice="Yes")
        self._stubbed_delivery(3, "delivery_unknown: the prompt may have reached the session")
        self.assertEqual(self.api._deliver_once(), 1)
        state = self.core.get_card(card["id"])
        self.assertEqual(state["delivery_state"], "unknown")
        self.assertIsNone(state["next_attempt_at"])
        self.assertEqual(self.api._deliver_once(), 0)

    def test_generic_refusal_still_runs_the_attempt_economy(self):
        card = self.make_card()
        self.core.answer_card(card["id"], choice="Yes")
        self._stubbed_delivery(1, "refused: something transient")
        self.assertEqual(self.api._deliver_once(), 1)
        state = self.core.get_card(card["id"])
        self.assertEqual(state["delivery_state"], "pending")
        self.assertEqual(state["delivery_attempts"], 1)

    def test_notice_routes_roundtrip_without_a_session(self):
        self.assertIn(("GET", "/notices"), self.api.router.routes)
        result = self.api.post_notice({
            "title": "The session archive is complete",
            "body": "16 chats archived, nothing deleted.",
            "source": "Session archive",
        })
        notice = result["notice"]
        self.assertTrue(result["created"])
        self.assertEqual(self.api.get_notices(), [notice])
        self.assertEqual(self.api.get_flow()["counts"]["notices_unread"], 1)
        self.assertEqual(self.api.post_read_notice(notice["id"])["marked_read"], 1)
        self.assertEqual(self.api.get_notices(), [])
        self.assertIsNotNone(self.api.post_archive_notice(notice["id"])["notice"]["archived_at"])

    def test_notice_route_rejects_a_question(self):
        with self.assertRaises(HTTPException) as caught:
            self.api.post_notice({"title": "Should I run now?"})
        self.assertEqual(caught.exception.status_code, 400)


if __name__ == "__main__":
    unittest.main()
