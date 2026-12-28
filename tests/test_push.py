from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))
sys.path.insert(0, str(ROOT / "mobile"))

import mono_flow_core as core  # noqa: E402
import push  # noqa: E402


def make_card(question: str = "Test card?") -> dict:
    card, _ = core.create_card(
        {
            "question": question,
            "options": ["Yes", "No"],
            "recommended": "Yes",
            "recommendation_reason": "Test.",
            "context": "The test card's background: this is the material that makes the question answerable.",
            "profile": "agent",
            "agent": "agent",
            "session_id": "test-session",
            "source": "test",
        }
    )
    return card


class PushStoreTest(unittest.TestCase):
    def test_existing_vapid_file_is_reused(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            root.joinpath("vapid.json").write_text(
                json.dumps({"private_key": "private", "public_key": "public"}),
                encoding="utf-8",
            )
            data = push.ensure_vapid(root)
            self.assertEqual(data, {"private_key": "private", "public_key": "public"})

    def test_subscriptions_are_deduplicated_and_removed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            first = {
                "endpoint": "https://push.example.test/one",
                "keys": {"p256dh": "a", "auth": "b"},
            }
            second = {
                "endpoint": "https://push.example.test/two",
                "keys": {"p256dh": "c", "auth": "d"},
            }
            self.assertEqual(push.add_subscription(root, first), 1)
            self.assertEqual(push.add_subscription(root, first), 1)
            self.assertEqual(push.add_subscription(root, second), 2)
            loaded = push.load_subscriptions(root)
            self.assertEqual(len(loaded), 2)
            self.assertEqual(push.remove_subscription(root, first["endpoint"]), 1)
            with self.assertRaises(ValueError):
                push.add_subscription(
                    root, {"endpoint": "http://plain.test/x", "keys": {"p256dh": "a", "auth": "b"}}
                )

    def test_payload_is_short_and_keeps_the_card_tag(self):
        payload = push.card_payload(
            {"id": "c1234567890ab", "question": "x" * 400, "topic": "receipts", "priority": 2}
        )
        self.assertEqual(payload["title"], "Mono-flow")
        self.assertEqual(payload["tag"], "c1234567890ab")
        self.assertLessEqual(len(payload["body"]), 170)
        self.assertTrue(payload["body"].startswith("receipts:"))

    def test_send_card_passes_a_vapid_object_not_the_pem_string(self):
        class FakeVapid:
            @classmethod
            def from_pem(cls, data):
                return ("vapid", data)

        class FakeWebPushException(Exception):
            pass

        captured = {}
        fake_pywebpush = types.ModuleType("pywebpush")
        fake_pywebpush.WebPushException = FakeWebPushException
        fake_pywebpush.webpush = lambda **kwargs: captured.update(kwargs)
        fake_py_vapid = types.ModuleType("py_vapid")
        fake_py_vapid.Vapid = FakeVapid

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            root.joinpath("vapid.json").write_text(
                json.dumps({"private_key": "-----BEGIN PRIVATE KEY-----\n", "public_key": "public"}),
                encoding="utf-8",
            )
            push.add_subscription(
                root,
                {
                    "endpoint": "https://push.example.test/one",
                    "keys": {"p256dh": "a", "auth": "b"},
                },
            )
            with mock.patch.dict(
                sys.modules, {"pywebpush": fake_pywebpush, "py_vapid": fake_py_vapid}
            ):
                sent, removed = push.send_card(
                    root, {"id": "c123", "topic": "test"}, push.load_subscriptions(root)
                )

        self.assertEqual((sent, removed), (1, 0))
        self.assertEqual(captured["vapid_private_key"], ("vapid", b"-----BEGIN PRIVATE KEY-----\n"))


class PushPollTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        os.environ["MONO_FLOW_DB"] = str(self.root / "flow.db")
        # The session check reads the profile's ledger, never the author's live
        # one: this test owns its own tiny profile root with one real session.
        os.environ["MONO_FLOW_PROFILES_ROOT"] = str(self.root / "profiles")
        os.environ["HERMES_SESSION_PROFILE"] = "agent"
        os.environ["HERMES_SESSION_ID"] = "test-session"
        os.environ["HERMES_SESSION_SOURCE"] = "test"
        state_db = self.root / "profiles" / "agent" / "state.db"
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

    def tearDown(self):
        self.tmp.cleanup()
        for key in (
            "MONO_FLOW_DB",
            "MONO_FLOW_PROFILES_ROOT",
            "HERMES_SESSION_PROFILE",
            "HERMES_SESSION_ID",
            "HERMES_SESSION_SOURCE",
        ):
            os.environ.pop(key, None)

    def test_poll_marks_a_card_seen_when_no_devices_exist(self):
        card = make_card()
        state = {"last_poll": card["created_at"] - 1, "seen": {}, "attempts": {}}
        push.poll_once(self.root, core.db_path(), state)
        self.assertIn(card["id"], state["seen"])
        saved = json.loads((self.root / "push_state.json").read_text(encoding="utf-8"))
        self.assertIn(card["id"], saved["seen"])

    def test_poll_sends_to_a_subscription_once(self):
        card = make_card("New card?")
        push.add_subscription(
            self.root,
            {
                "endpoint": "https://push.example.test/one",
                "keys": {"p256dh": "a", "auth": "b"},
            },
        )
        state = {"last_poll": card["created_at"] - 1, "seen": {}, "attempts": {}}
        calls = []

        def fake_send(root, card, subscriptions=None):
            calls.append(card["id"])
            return 1, 0

        with mock.patch.object(push, "send_card", fake_send):
            push.poll_once(self.root, core.db_path(), state)
            push.poll_once(self.root, core.db_path(), state)
        self.assertEqual(calls, [card["id"]])
        self.assertIn(card["id"], state["seen"])

    def test_poll_gives_up_after_five_failed_attempts(self):
        card = make_card("Stuck now?")
        push.add_subscription(
            self.root,
            {
                "endpoint": "https://push.example.test/one",
                "keys": {"p256dh": "a", "auth": "b"},
            },
        )
        state = {"last_poll": card["created_at"] - 1, "seen": {}, "attempts": {}}

        with mock.patch.object(push, "send_card", lambda *a, **k: (0, 0)):
            for _ in range(push.MAX_ATTEMPTS):
                push.poll_once(self.root, core.db_path(), state)

        self.assertIn(card["id"], state["seen"])
        self.assertNotIn(card["id"], state["attempts"])


if __name__ == "__main__":
    unittest.main()
