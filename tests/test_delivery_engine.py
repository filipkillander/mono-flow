from __future__ import annotations

import os
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))

import mono_flow_core as core
import mono_flow_delivery as delivery

SESSION = "session-engine-1"


class DeliveryEngineTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        os.environ["MONO_FLOW_DB"] = str(root / "flow.db")
        os.environ["MONO_FLOW_PROFILES_ROOT"] = str(root / "profiles")
        os.environ["HERMES_HOME"] = str(ROOT)
        os.environ["HERMES_SESSION_PROFILE"] = "agent"
        os.environ["HERMES_SESSION_ID"] = SESSION
        self.state_db = root / "profiles" / "agent" / "state.db"
        self.state_db.parent.mkdir(parents=True)
        conn = sqlite3.connect(self.state_db)
        conn.execute(
            "CREATE TABLE sessions (id TEXT PRIMARY KEY, source TEXT NOT NULL DEFAULT '',"
            " started_at REAL NOT NULL DEFAULT 0, ended_at REAL)"
        )
        conn.execute(
            "CREATE TABLE messages (session_id TEXT, role TEXT, content TEXT, timestamp REAL)"
        )
        conn.execute(
            "INSERT INTO sessions(id, source, started_at) VALUES(?, 'api_server', ?)",
            (SESSION, time.time()),
        )
        conn.commit()
        conn.close()
        card = core.create_card(
            {
                "question": "Publish?",
                "options": ["Yes", "No"],
                "recommended": "Yes",
                "recommendation_reason": "Ready.",
                "context": "The publishing question's background: the file is reviewed and only waiting for the go-ahead.",
            }
        )[0]
        self.card = core.answer_card(card["id"], choice="Yes")

    def tearDown(self):
        self.tmp.cleanup()
        for key in (
            "MONO_FLOW_DB",
            "MONO_FLOW_PROFILES_ROOT",
            "HERMES_HOME",
            "HERMES_SESSION_PROFILE",
            "HERMES_SESSION_ID",
        ):
            os.environ.pop(key, None)

    def add_assistant_message(self, content: str = "Done."):
        conn = sqlite3.connect(self.state_db)
        conn.execute(
            "INSERT INTO messages VALUES(?, 'assistant', ?, ?)",
            (SESSION, content, time.time() + 1),
        )
        conn.commit()
        conn.close()

    def test_an_admission_is_not_a_receipt(self):
        original = delivery._ws_deliver
        delivery._ws_deliver = lambda profile, session_id, prompt, allow_recovery=False: (0, "admitted status=queued")
        try:
            self.assertEqual(delivery._deliver_once(), 1)
        finally:
            delivery._ws_deliver = original
        self.assertEqual(core.get_card(self.card["id"])["delivery_state"], "admitted")
        self.assertEqual(core.confirm_admissions(), [])
        self.add_assistant_message()
        self.assertEqual(core.confirm_admissions(), [self.card["id"]])
        self.assertEqual(core.get_card(self.card["id"])["delivery_state"], "delivered")

    def test_a_rejection_reply_is_rejected_not_delivered(self):
        original = delivery._ws_deliver
        delivery._ws_deliver = lambda profile, session_id, prompt, allow_recovery=False: (0, "admitted status=queued")
        try:
            delivery._deliver_once()
        finally:
            delivery._ws_deliver = original
        rejection = (
            "⚠️ This chat belongs to a scheduled job and only runs that job, "
            "so your message was not run. Start a new chat to send it."
        )
        self.add_assistant_message(rejection)
        self.assertEqual(core.confirm_admissions(), [])
        state = core.get_card(self.card["id"])
        self.assertEqual(state["delivery_state"], "rejected")
        self.assertIn("rejected", state["delivery_error"])
        self.assertIsNone(state["next_attempt_at"])
        report = core.audit()
        self.assertEqual(
            [item["id"] for item in report["delivery_rejected"]], [self.card["id"]]
        )
        self.assertEqual(report["attention"]["delivery_rejected"], 1)
        self.assertFalse(report["ok"])

    def test_a_tool_step_without_text_is_not_a_receipt(self):
        original = delivery._ws_deliver
        delivery._ws_deliver = lambda profile, session_id, prompt, allow_recovery=False: (0, "admitted status=queued")
        try:
            delivery._deliver_once()
        finally:
            delivery._ws_deliver = original
        # An assistant message with empty text is a tool step, not an answer.
        self.add_assistant_message("")
        self.assertEqual(core.confirm_admissions(), [])
        self.assertEqual(
            core.get_card(self.card["id"])["delivery_state"], "admitted"
        )

    def test_a_cron_owned_session_is_rejected_before_any_submit(self):
        conn = sqlite3.connect(self.state_db)
        conn.execute("UPDATE sessions SET source='cron' WHERE id=?", (SESSION,))
        conn.commit()
        conn.close()
        called: list[tuple] = []
        original = delivery._ws_deliver
        delivery._ws_deliver = lambda *args, **kw: called.append((args, kw)) or (0, "admitted")
        try:
            self.assertEqual(delivery._deliver_once(), 1)
        finally:
            delivery._ws_deliver = original
        self.assertEqual(called, [], "a cron session must never get a submit")
        state = core.get_card(self.card["id"])
        self.assertEqual(state["delivery_state"], "rejected")
        self.assertIn("scheduled job", state["delivery_error"])
        self.assertIsNone(state["next_attempt_at"])

    def test_a_read_only_session_is_terminal(self):
        original = delivery._ws_deliver
        delivery._ws_deliver = lambda profile, session_id, prompt, allow_recovery=False: (
            1,
            "refused: session_read_only data={'reason': 'session_read_only'}",
        )
        try:
            delivery._deliver_once()
        finally:
            delivery._ws_deliver = original
        state = core.get_card(self.card["id"])
        self.assertEqual(state["delivery_state"], "undeliverable")
        self.assertIsNone(state["next_attempt_at"])

    def test_help_never_becomes_a_second_daemon(self):
        with self.assertRaises(SystemExit) as caught:
            delivery.main(["--help"])
        self.assertEqual(caught.exception.code, 0)

    def test_a_vanished_interpreter_is_resolved_again(self):
        """A reinstall removes the venv under a live engine.

        The cached path must then not be reused: every delivery fell on
        FileNotFoundError in 95 log lines between 2026-12-14 and 2026-12-15.
        """
        gone = self.tmp.name + "/installs/gone/environments/gone/venv/bin/python"
        original = delivery._DELIVERY_PYTHON
        try:
            delivery._DELIVERY_PYTHON = gone
            resolved = delivery._delivery_python()
        finally:
            delivery._DELIVERY_PYTHON = original
        self.assertNotEqual(resolved, gone)
        self.assertTrue(Path(resolved).is_file())

    def test_only_one_heartbeat_holds_the_store(self):
        self.assertTrue(delivery.acquire_worker_lock())
        other = Path(core.db_path()).parent / "delivery.lock"
        probe = other.open("a+", encoding="utf-8")
        try:
            import fcntl

            with self.assertRaises(BlockingIOError):
                fcntl.flock(probe.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            probe.close()


class DeliveryConsentTests(unittest.TestCase):
    """A billable recovery run only starts from an answer that allowed it."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        os.environ["MONO_FLOW_DB"] = str(root / "flow.db")
        os.environ["MONO_FLOW_PROFILES_ROOT"] = str(root / "profiles")
        os.environ["HERMES_SESSION_PROFILE"] = "agent"
        os.environ["HERMES_SESSION_ID"] = SESSION
        state_db = root / "profiles" / "agent" / "state.db"
        state_db.parent.mkdir(parents=True)
        conn = sqlite3.connect(state_db)
        conn.execute(
            "CREATE TABLE sessions (id TEXT PRIMARY KEY, source TEXT NOT NULL DEFAULT '',"
            " started_at REAL NOT NULL DEFAULT 0, ended_at REAL)"
        )
        conn.execute(
            "CREATE TABLE messages (session_id TEXT, role TEXT, content TEXT, timestamp REAL)"
        )
        conn.execute(
            "INSERT INTO sessions(id, source, started_at) VALUES(?, 'api_server', ?)",
            (SESSION, time.time()),
        )
        conn.commit()
        conn.close()

    def tearDown(self):
        self.tmp.cleanup()
        for key in (
            "MONO_FLOW_DB",
            "MONO_FLOW_PROFILES_ROOT",
            "HERMES_SESSION_PROFILE",
            "HERMES_SESSION_ID",
        ):
            os.environ.pop(key, None)

    def _answered_card(self, allow_recovery: bool) -> dict:
        card = core.create_card(
            {
                "question": "Publish?",
                "options": ["Yes", "No"],
                "recommended": "Yes",
                "recommendation_reason": "Ready.",
                "context": "The publishing question's background: the file is reviewed and only waiting for the go-ahead.",
            }
        )[0]
        return core.answer_card(card["id"], choice="Yes", via="desktop", allow_recovery=allow_recovery)

    def test_an_unconsented_recovery_ends_undeliverable(self):
        card = self._answered_card(allow_recovery=False)
        seen: list[bool] = []
        original = delivery._ws_deliver

        def stub(profile, session_id, prompt, allow_recovery=False):
            seen.append(allow_recovery)
            return 4, "recovery_not_consented: the target session has ended"

        delivery._ws_deliver = stub
        try:
            self.assertEqual(delivery._deliver_once(), 1)
        finally:
            delivery._ws_deliver = original
        self.assertEqual(seen, [False])
        state = core.get_card(card["id"])
        self.assertEqual(state["delivery_state"], "undeliverable")
        self.assertIn("recovery_not_consented", state["delivery_error"])
        self.assertIsNone(state["next_attempt_at"])

    def test_consent_reaches_the_delivery_child(self):
        self._answered_card(allow_recovery=True)
        seen: list[bool] = []
        original = delivery._ws_deliver

        def stub(profile, session_id, prompt, allow_recovery=False):
            seen.append(allow_recovery)
            return 0, "admitted status=queued"

        delivery._ws_deliver = stub
        try:
            delivery._deliver_once()
        finally:
            delivery._ws_deliver = original
        self.assertEqual(seen, [True])

    def test_delivery_child_env_is_profile_scoped(self):
        os.environ["BWS_ACCESS_TOKEN"] = "bws-secret"
        try:
            env = delivery._child_env("agent")
        finally:
            os.environ.pop("BWS_ACCESS_TOKEN", None)
        self.assertNotIn("BWS_ACCESS_TOKEN", env)
        self.assertEqual(env["HERMES_HOME"], str(core.profile_home("agent")))
        self.assertEqual(env["HERMES_PROFILE"], "agent")


if __name__ == "__main__":
    unittest.main()
