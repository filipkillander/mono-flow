"""A flow answer must never be replied into somebody else's conversation.

The card's session is where the question came from. For a chat session that
belongs to another person, delivering the answer there produced unexplained
technical messages in their thread, so the engine redirects the answer to the
most recent attended session instead and records where it went.
"""

from __future__ import annotations

import json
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

PHOTON_SESSION = "photon-session-other-person"
DESKTOP_SESSION = "desktop-session-1"
PRINCIPAL_NUMBER = "+46700000001"


class DeliveryRedirectTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        os.environ["MONO_FLOW_DB"] = str(root / "flow.db")
        os.environ["MONO_FLOW_PROFILES_ROOT"] = str(root / "profiles")
        os.environ["HERMES_HOME"] = str(ROOT)
        os.environ["HERMES_SESSION_PROFILE"] = "agent"
        os.environ["HERMES_SESSION_ID"] = PHOTON_SESSION
        self.state_db = root / "profiles" / "agent" / "state.db"
        self.state_db.parent.mkdir(parents=True)
        conn = sqlite3.connect(self.state_db)
        conn.execute(
            "CREATE TABLE sessions (id TEXT PRIMARY KEY, source TEXT NOT NULL DEFAULT '',"
            " session_key TEXT NOT NULL DEFAULT '', started_at REAL NOT NULL DEFAULT 0,"
            " last_activity_at REAL NOT NULL DEFAULT 0, ended_at REAL)"
        )
        conn.execute(
            "CREATE TABLE messages (session_id TEXT, role TEXT, content TEXT,"
            " timestamp REAL, active INTEGER DEFAULT 1)"
        )
        now = time.time()
        conn.execute(
            "INSERT INTO sessions VALUES(?, 'photon', ?, ?, ?, NULL)",
            (PHOTON_SESSION, "agent:agent:photon:dm:any;-;+46700000002", now - 60, now - 60),
        )
        conn.execute(
            "INSERT INTO sessions VALUES(?, 'desktop', '', ?, ?, NULL)",
            (DESKTOP_SESSION, now - 10, now - 10),
        )
        conn.commit()
        conn.close()
        card = core.create_card(
            {
                "question": "Ska jag flytta påminnelsen?",
                "options": ["Ja", "Nej"],
                "recommended": "Ja",
                "recommendation_reason": "Den avbröts.",
                "context": "Påminnelsen avbröts och nådde aldrig fram till mottagaren.",
            }
        )[0]
        self.card = core.answer_card(card["id"], choice="Ja")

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

    def write_principals(self, table: dict) -> None:
        path = core.db_path().parent / "principals.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(table), encoding="utf-8")

    # --- the decision itself -------------------------------------------------

    def test_another_persons_chat_is_redirected(self):
        decision, reason = core.delivery_target_for_session(
            "agent", PHOTON_SESSION, table={"photon": [PRINCIPAL_NUMBER]}
        )
        self.assertEqual(decision, "redirect")
        self.assertIn("another person", reason)

    def test_the_humans_own_chat_is_delivered(self):
        conn = sqlite3.connect(self.state_db)
        conn.execute(
            "UPDATE sessions SET session_key=? WHERE id=?",
            (f"agent:agent:photon:dm:any;-;{PRINCIPAL_NUMBER}", PHOTON_SESSION),
        )
        conn.commit()
        conn.close()
        decision, _ = core.delivery_target_for_session(
            "agent", PHOTON_SESSION, table={"photon": [PRINCIPAL_NUMBER]}
        )
        self.assertEqual(decision, "deliver")

    def test_a_work_session_is_delivered(self):
        decision, _ = core.delivery_target_for_session("agent", DESKTOP_SESSION, table={})
        self.assertEqual(decision, "deliver")

    # --- the engine ----------------------------------------------------------

    def test_answer_is_worked_in_the_attended_session_instead(self):
        self.write_principals({"photon": [PRINCIPAL_NUMBER]})
        calls = []
        original = delivery._ws_deliver

        def fake(profile, session_id, prompt, allow_recovery=False):
            calls.append((session_id, prompt))
            return 0, "admitted status=queued"

        delivery._ws_deliver = fake
        try:
            self.assertEqual(delivery._deliver_once(), 1)
        finally:
            delivery._ws_deliver = original
        self.assertEqual(len(calls), 1)
        target, prompt = calls[0]
        self.assertEqual(target, DESKTOP_SESSION)
        self.assertIn("kept out of another person's chat", prompt)
        state = core.get_card(self.card["id"])
        self.assertEqual(state["session_id"], PHOTON_SESSION)
        self.assertEqual(state["delivery_target"], DESKTOP_SESSION)

    def test_the_redirected_answer_is_confirmed_in_the_target_session(self):
        self.write_principals({"photon": [PRINCIPAL_NUMBER]})
        original = delivery._ws_deliver
        delivery._ws_deliver = lambda profile, session_id, prompt, allow_recovery=False: (0, "admitted")
        try:
            delivery._deliver_once()
        finally:
            delivery._ws_deliver = original
        # A reply in the other person's chat proves nothing: it is not the target.
        conn = sqlite3.connect(self.state_db)
        conn.execute(
            "INSERT INTO messages VALUES(?, 'assistant', 'tekniskt svar', ?, 1)",
            (PHOTON_SESSION, time.time() + 1),
        )
        conn.commit()
        conn.close()
        self.assertEqual(core.confirm_admissions(), [])
        conn = sqlite3.connect(self.state_db)
        conn.execute(
            "INSERT INTO messages VALUES(?, 'assistant', 'Klart, påminnelsen är flyttad.', ?, 1)",
            (DESKTOP_SESSION, time.time() + 2),
        )
        conn.commit()
        conn.close()
        self.assertEqual(core.confirm_admissions(), [self.card["id"]])
        self.assertEqual(core.get_card(self.card["id"])["delivery_state"], "delivered")

    def test_without_an_attended_session_the_answer_is_not_sent_anywhere(self):
        self.write_principals({"photon": [PRINCIPAL_NUMBER]})
        conn = sqlite3.connect(self.state_db)
        conn.execute("DELETE FROM sessions WHERE id=?", (DESKTOP_SESSION,))
        conn.commit()
        conn.close()
        called = []
        original = delivery._ws_deliver
        delivery._ws_deliver = lambda *args, **kwargs: called.append(args) or (0, "")
        try:
            delivery._deliver_once()
        finally:
            delivery._ws_deliver = original
        self.assertEqual(called, [])
        state = core.get_card(self.card["id"])
        self.assertNotEqual(state["delivery_state"], "delivered")
        self.assertIn("no attended session", state["delivery_error"])


if __name__ == "__main__":
    unittest.main()
