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

import mono_flow_core as core  # noqa: E402

# A real session id is 70 characters: `local-` plus 64 hex. The truncated form
# keeps the prefix, which is exactly why a length test cannot catch it.
LONG_SESSION = "local-" + "0f1e2d3c4b5a69788796a5b4c3d2e1f0" + "0123456789abcdef0123456789abcdef"
TRUNCATED_SESSION = LONG_SESSION[: len("local-") + 6]


def write_session_ledger(root: Path, profile: str, session_ids) -> Path:
    """A profile's Hermes session ledger, built in the temp root.

    The store never reads the live `flow.db` in a test, and it reads the ledger
    the same way: only the profile directory this test creates.
    """
    path = root / "profiles" / profile / "state.db"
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
            (session_id, "desktop", time.time()),
        )
    conn.commit()
    conn.close()
    return path


class MonoFlowCoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["MONO_FLOW_ROOT"] = self.tmp.name
        os.environ["MONO_FLOW_DB"] = str(Path(self.tmp.name) / "flow.db")
        os.environ["HERMES_SESSION_PROFILE"] = "agent"
        os.environ["HERMES_SESSION_ID"] = "session-test-1"
        os.environ["HERMES_SESSION_SOURCE"] = "desktop"
        write_session_ledger(Path(self.tmp.name), "agent", ["session-test-1", LONG_SESSION])

    def tearDown(self):
        self.tmp.cleanup()
        for key in ("MONO_FLOW_ROOT", "MONO_FLOW_DB", "HERMES_SESSION_PROFILE", "HERMES_SESSION_ID", "HERMES_SESSION_SOURCE", "MONO_FLOW_PROFILES_ROOT"):
            os.environ.pop(key, None)

    def card(self, **overrides):
        payload = {
            "question": "Should I publish now?",
            "options": ["Publish now", "Wait until Friday"],
            "recommended": "Publish now",
            "recommendation_reason": "The file is already reviewed.",
            "context": "The file is reviewed and the release is on Friday, so the question is about timing.",
            "topic": "release",
        }
        payload.update(overrides)
        return core.create_card(payload)

    def test_open_cards_are_listed_oldest_first_regardless_of_priority(self):
        """The open queue is a timeline; priority must not reorder it.

        Regression: the list sorted ``priority DESC, created_at ASC``, so a
        high-priority card created late jumped ahead of older unanswered work
        and the ages read 4 h, 1 h, 50 min, 28 min. Cards are now created in
        mixed order and with mixed priority and still come back oldest first,
        newest last, with priority carried as a field only.
        """
        # (question, priority, created_at): insertion order deliberately does
        # not match creation time, and priorities disagree with both.
        specs = [
            ("Created first, low priority?", 0, 1000.0),
            ("Created second, high priority?", 3, 2000.0),
            ("Created third, medium priority?", 2, 3000.0),
            ("Created fourth, low priority?", 0, 4000.0),
            ("Created fifth, highest priority?", 3, 5000.0),
        ]
        created = []
        for question, priority, _created_at in specs:
            card, is_new = self.card(question=question, priority=priority)
            self.assertTrue(is_new)
            created.append((card["id"], _created_at))

        # Pin the creation times after insert so no wall-clock ordering or
        # insertion order can accidentally satisfy the assertion.
        conn = core.connect()
        try:
            for card_id, created_at in created:
                conn.execute(
                    "UPDATE cards SET created_at=? WHERE id=?", (created_at, card_id)
                )
        finally:
            conn.close()

        listed = core.list_cards("open")
        expected = [card_id for card_id, _ in sorted(created, key=lambda item: item[1])]
        self.assertEqual([card["id"] for card in listed], expected)

        # Priority is still present on every card; it just no longer orders.
        self.assertEqual({card["priority"] for card in listed}, {0, 2, 3})
        self.assertEqual(listed[1]["priority"], 3)

        # A card that leaves the open state (dismissed/expired) is not mixed
        # back into the timeline.
        dismissed, _ = self.card(question="Closes and leaves the queue?", priority=1)
        core.dismiss_card(dismissed["id"], reason="Testing that the queue stays clean.")
        self.assertNotIn(dismissed["id"], [card["id"] for card in core.list_cards("open")])


    def test_two_options_require_a_recommendation(self):
        with self.assertRaises(core.ValidationError):
            core.create_card({"question": "Choose", "options": ["A", "B"]})

    def test_every_card_needs_the_background(self):
        """Regression: a two-option card with no background entered the flow.

        The phone page showed only question, why and options, so a card with an
        empty `context` asked the reader to guess what it was about.
        """
        with self.assertRaises(core.ValidationError) as caught:
            core.create_card({
                "question": "Are today's points correct?",
                "options": ["Yes, run", "I will adjust"],
                "recommended": "Yes, run",
                "recommendation_reason": "The points are checked against the calendar.",
            })
        self.assertIn("context", str(caught.exception))

    def test_a_short_background_is_not_enough(self):
        with self.assertRaises(core.ValidationError):
            core.create_card({
                "question": "Do you want me to close the gate?",
                "options": ["Yes", "No"],
                "recommended": "Yes",
                "recommendation_reason": "The question concerns the flow's quality.",
                "context": "Too short.",
            })

    def test_an_edit_cannot_strip_the_background(self):
        card, _ = self.card()
        with self.assertRaises(core.ValidationError):
            core.edit_card(card["id"], {"context": "Gone."})

    def test_recommended_option_is_marked_on_the_card(self):
        card, _ = self.card()
        self.assertEqual(
            {item["label"]: item["recommended"] for item in card["options"]},
            {"Publish now": True, "Wait until Friday": False},
        )

    def test_one_option_requires_a_reason(self):
        with self.assertRaises(core.ValidationError):
            core.create_card({"question": "May I?", "options": ["Yes"]})

    def test_free_text_only_card_needs_a_reason(self):
        with self.assertRaises(core.ValidationError):
            core.create_card({"question": "How do you want it?"})
        card, created = core.create_card({
            "question": "How do you want it?",
            "single_reason": "The question has no meaningful options.",
            "context": "Three approved logos are in the release folder and all work.",
        })
        self.assertTrue(created)
        self.assertEqual(card["options"], [])
        self.assertEqual(card["session_id"], "session-test-1")

    def test_a_status_line_is_not_a_card(self):
        """Regression: a bulk notice with no question in it entered the flow."""
        with self.assertRaises(core.ValidationError):
            core.create_card({
                "question": "Blocked cards on the agent board: 1 row(s) to look at",
                "context": "🟡 t_abc123def — Release plan: publish the new design — waiting for a decision",
                "single_reason": "This is a notice from the blocked-card review job, not a decision.",
                "topic": "kanban",
            })

    def test_question_must_be_answerable(self):
        with self.assertRaises(core.ValidationError):
            core.create_card({"question": "Choose", "options": ["A", "B"], "recommended": "A"})

    def test_one_option_card_needs_background(self):
        with self.assertRaises(core.ValidationError):
            core.create_card({
                "question": "May I delete the test branch?",
                "options": ["Delete"],
                "single_reason": "The branch is merged and there is no other way.",
            })
        card, _ = core.create_card({
            "question": "May I delete the test branch?",
            "options": ["Delete"],
            "single_reason": "The branch is merged and there is no other way.",
            "context": "The branch is merged, tested and locked to this task since yesterday.",
        })
        self.assertIn("merged", card["context"])

    def test_reason_cannot_repeat_the_question(self):
        with self.assertRaises(core.ValidationError):
            core.create_card({
                "question": "Should I leave the cards as they are?",
                "single_reason": "Should I leave the cards as they are?",
                "context": "A blocked card is on the board and the loop does not touch it.",
            })

    def test_zero_option_card_that_names_two_paths_is_refused(self):
        """Regression: a card left out the paths it named."""
        with self.assertRaises(core.ValidationError):
            core.create_card({
                "question": "Should I delete what belongs to the nightly job, "
                            "or do you want to keep it as history?",
                "single_reason": "The job was created for debugging; the data can be deleted, "
                                 "saved as history or left for now.",
                "context": "The cron job was created for debugging and the question was left open yesterday.",
            })
        card, _ = core.create_card({
            "question": "Should I close the old card now?",
            "options": "Close now",
            "single_reason": "The card is about a completed repair and has already been answered.",
            "context": "The repair is verified green in today's read and the card is closed.",
        })
        self.assertEqual(card["options"][0]["label"], "Close now")

    def test_text_over_the_cap_is_refused_not_truncated(self):
        with self.assertRaises(core.ValidationError):
            core.create_card({
                "question": "Should I publish now?",
                "options": ["Yes", "No"],
                "recommended": "Yes",
                "context": "x" * (core.MAX_CONTEXT + 1),
            })

    def test_retry_with_same_question_returns_the_open_card(self):
        first, created = self.card()
        second, created_again = self.card()
        self.assertTrue(created)
        self.assertFalse(created_again)
        self.assertEqual(first["id"], second["id"])
        self.assertEqual(core.summary()["open"], 1)

    def test_answer_marks_delivery_pending_and_frees_the_dedupe_key(self):
        card, _ = self.card()
        answered = core.answer_card(card["id"], choice="Publish now")
        self.assertEqual(answered["status"], "answered")
        self.assertEqual(answered["answer"], "Publish now")
        self.assertEqual(answered["delivery_state"], "pending")
        self.assertIsNone(answered["dedupe_key"])
        again = core.answer_card(card["id"], text="double")
        self.assertEqual(again["answer"], "Publish now")
        fresh, created = self.card()
        self.assertTrue(created)
        self.assertNotEqual(fresh["id"], card["id"])

    def test_delivery_claim_and_success(self):
        card, _ = self.card()
        core.answer_card(card["id"], text="Run")
        claimed = core.claim_deliveries()
        self.assertEqual([item["id"] for item in claimed], [card["id"]])
        self.assertEqual(core.claim_deliveries(), [])
        core.mark_delivery([card["id"]], True, "exit=0")
        done = core.get_card(card["id"])
        self.assertEqual(done["delivery_state"], "delivered")

    def test_delivery_failure_backs_off_then_fails(self):
        card, _ = self.card()
        core.answer_card(card["id"], text="Run")
        core.mark_delivery([card["id"]], False, "session busy")
        current = core.get_card(card["id"])
        self.assertEqual(current["delivery_state"], "pending")
        self.assertEqual(current["delivery_attempts"], 1)
        core.mark_delivery([card["id"]], False, "still busy")
        current = core.get_card(card["id"])
        self.assertEqual(current["delivery_attempts"], 2)
        for _ in range(3):
            core.mark_delivery([card["id"]], False, "nope")
        self.assertEqual(core.get_card(card["id"])["delivery_state"], "failed")

    def test_audit_flags_duplicates_and_missing_session(self):
        saved_session = os.environ.pop("HERMES_SESSION_ID", "")
        try:
            core.create_card({
                "question": "Same question?",
                "single_reason": "Only one reasonable answer.",
                "context": "Only one reasonable answer exists and that is to wait until Friday.",
                "dedupe_key": "one",
            })
        finally:
            os.environ["HERMES_SESSION_ID"] = saved_session
        core.create_card({
            "question": "Same question?",
            "single_reason": "Only one reasonable answer.",
            "context": "Only one reasonable answer exists and that is to wait until Friday.",
            "dedupe_key": "two",
        })
        report = core.audit()
        self.assertEqual(len(report["duplicates"]), 1)
        self.assertEqual(len(report["missing_session"]), 1)
        self.assertFalse(report["ok"])

    def test_failed_delivery_can_be_retried(self):
        card, _ = self.card()
        core.answer_card(card["id"], text="Run")
        for _ in range(5):
            core.mark_delivery([card["id"]], False, "session busy")
        self.assertEqual(core.get_card(card["id"])["delivery_state"], "failed")
        summary = core.summary()
        self.assertEqual(summary["failed_delivery"], 1)
        self.assertEqual(summary["pending_delivery"], 0)
        retried = core.retry_delivery(card["id"])
        self.assertEqual(retried["delivery_state"], "pending")
        self.assertEqual(retried["delivery_attempts"], 0)
        self.assertEqual(core.summary()["pending_delivery"], 1)
        self.assertEqual(core.summary()["failed_delivery"], 0)
        self.assertEqual([item["id"] for item in core.claim_deliveries()], [card["id"]])

    def test_session_read_only_is_marked_terminal_undeliverable(self):
        card, _ = self.card()
        core.answer_card(card["id"], text="Run")
        core.mark_undeliverable([card["id"]], "session_read_only — the target session has ended")
        current = core.get_card(card["id"])
        self.assertEqual(current["delivery_state"], "undeliverable")
        self.assertIsNone(current["next_attempt_at"])
        self.assertEqual(current["delivery_attempts"], 0)
        self.assertIn("session_read_only", current["delivery_error"])
        # The terminal state is never claimed again.
        self.assertEqual(core.claim_deliveries(), [])
        # It is honestly visible without reading as an ongoing failure.
        report = core.audit()
        self.assertEqual(report["delivery_failed"], [])
        self.assertEqual([item["id"] for item in report["delivery_undeliverable"]], [card["id"]])
        # An undelivered answer is always attention: it is an answer nobody has read.
        self.assertFalse(report["ok"])
        self.assertEqual(report["attention"]["delivery_undeliverable"], 1)
        self.assertEqual(core.summary()["undeliverable_delivery"], 1)
        self.assertEqual(core.summary()["pending_delivery"], 0)

    def test_delivered_card_is_never_undeliverable(self):
        card, _ = self.card()
        core.answer_card(card["id"], text="Run")
        core.mark_delivery([card["id"]], True, "exit=0")
        core.mark_undeliverable([card["id"]], "late refusal")
        self.assertEqual(core.get_card(card["id"])["delivery_state"], "delivered")

    def test_parking_does_not_ping(self):
        card, _ = self.card()
        parked = core.park_card(card["id"], "waiting for customer")
        self.assertEqual(parked["status"], "parked")
        self.assertEqual(parked["delivery_state"], "none")
        self.assertEqual(core.claim_deliveries(), [])

    def test_dismiss_closes_an_open_card(self):
        card, _ = self.card()
        closed = core.dismiss_card(card["id"], "duplicate", status="expired")
        self.assertEqual(closed["status"], "expired")
        self.assertIsNone(closed["dedupe_key"])

    def test_dismiss_refuses_an_answered_card(self):
        """Regression: dismiss returned the card as if it had closed it."""
        card, _ = self.card()
        answered = core.answer_card(card["id"], choice="Publish now")
        with self.assertRaises(core.ValidationError):
            core.dismiss_card(card["id"], "old", status="expired")
        current = core.get_card(card["id"])
        self.assertEqual(current["status"], answered["status"])
        self.assertEqual(current["delivery_state"], answered["delivery_state"])
        self.assertEqual(core.summary()["expired"], 0)

    def test_dismiss_refuses_an_unknown_card(self):
        with self.assertRaises(core.ValidationError):
            core.dismiss_card("doesnotexist", "cleanup", status="dismissed")

    def test_edit_adds_an_option_without_changing_the_card_id(self):
        """Regression: adding a fourth option forced dismiss plus a new post."""
        card, _ = self.card()
        edited = core.edit_card(
            card["id"],
            {"add_options": [{"label": "Add to the idea list", "detail": ""}]},
        )
        self.assertEqual(edited["id"], card["id"])
        self.assertEqual([item["label"] for item in edited["options"]], [
            "Publish now", "Wait until Friday", "Add to the idea list",
        ])
        self.assertEqual(edited["recommended"], "Publish now")
        self.assertEqual(edited["status"], "open")

    def test_edit_keeps_the_answer_thread(self):
        card, _ = self.card()
        core.edit_card(card["id"], {"context": "Updated background before the answer: the file is reviewed and ready to publish."})
        answered = core.answer_card(card["id"], choice="Wait until Friday")
        self.assertEqual(answered["id"], card["id"])
        self.assertEqual(answered["status"], "answered")

    def test_edit_refuses_a_closed_card(self):
        card, _ = self.card()
        core.answer_card(card["id"], choice="Publish now")
        with self.assertRaises(core.ValidationError):
            core.edit_card(card["id"], {"context": "Too late: the card is already answered and cannot change."})

    def test_edit_refuses_a_duplicate_option(self):
        card, _ = self.card()
        with self.assertRaises(core.ValidationError):
            core.edit_card(card["id"], {"add_options": [{"label": "Publish now"}]})

    def test_edit_without_priority_keeps_the_existing_priority(self):
        card, _ = self.card(priority=2)
        edited = core.edit_card(card["id"], {"context": "Only the background changes here: the question and options stay as they were."})
        self.assertEqual(edited["priority"], 2)

    def test_edit_still_obeys_the_information_floor(self):
        card, _ = self.card()
        with self.assertRaises(core.ValidationError):
            core.edit_card(card["id"], {"question": "Blocked cards: one row to look at"})


class SessionLedgerGateTests(unittest.TestCase):
    """A card must never be posted for a session that cannot answer it.

    Regression: a card was posted with a truncated id instead of the real one.
    The session had already ended, ws-delivery refused five times and the
    answer the user wrote could never reach it.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        os.environ["MONO_FLOW_ROOT"] = self.tmp.name
        os.environ["MONO_FLOW_DB"] = str(self.root / "flow.db")
        os.environ["HERMES_SESSION_PROFILE"] = "agent"
        os.environ["HERMES_SESSION_ID"] = LONG_SESSION
        os.environ["HERMES_SESSION_SOURCE"] = "desktop"
        write_session_ledger(self.root, "agent", [LONG_SESSION])

    def tearDown(self):
        self.tmp.cleanup()
        for key in ("MONO_FLOW_ROOT", "MONO_FLOW_DB", "HERMES_SESSION_PROFILE", "HERMES_SESSION_ID", "HERMES_SESSION_SOURCE", "MONO_FLOW_PROFILES_ROOT"):
            os.environ.pop(key, None)

    def payload(self, **overrides):
        data = {
            "question": "Should I publish the re-cut now?",
            "options": ["Publish now", "Wait until Friday"],
            "recommended": "Publish now",
            "recommendation_reason": "The file is already reviewed.",
            "context": "The re-cut is reviewed and the release is on Friday, so the question is about timing.",
            "topic": "release",
        }
        data.update(overrides)
        return data

    def test_a_truncated_session_id_is_refused_at_post(self):
        saved = os.environ.pop("HERMES_SESSION_ID", "")
        try:
            with self.assertRaises(core.ValidationError) as caught:
                core.create_card(self.payload(session_id=TRUNCATED_SESSION))
        finally:
            os.environ["HERMES_SESSION_ID"] = saved
        message = str(caught.exception)
        self.assertIn("truncated", message)
        self.assertIn(LONG_SESSION, message)
        # The refusal happens before the row exists, so no card is left behind.
        self.assertEqual(core.list_cards("all"), [])

    def test_an_unknown_session_id_is_refused_at_post(self):
        saved = os.environ.pop("HERMES_SESSION_ID", "")
        try:
            with self.assertRaises(core.ValidationError) as caught:
                core.create_card(self.payload(session_id="local-" + "0" * 64))
        finally:
            os.environ["HERMES_SESSION_ID"] = saved
        self.assertIn("does not exist", str(caught.exception))
        self.assertEqual(core.list_cards("all"), [])

    def test_a_card_bound_to_another_session_is_refused(self):
        """The card belongs to the session that posts it, not any verified one."""
        other = "local-" + "a" * 64
        write_session_ledger(self.root, "agent", [LONG_SESSION, other])
        with self.assertRaises(core.ValidationError) as caught:
            core.create_card(self.payload(session_id=other))
        self.assertIn("bind to the session that posts it", str(caught.exception))
        self.assertEqual(core.list_cards("all"), [])

    def test_a_verified_session_id_still_posts_normally(self):
        card, created = core.create_card(self.payload(session_id=LONG_SESSION))
        self.assertTrue(created)
        self.assertEqual(card["session_id"], LONG_SESSION)
        self.assertEqual(card["session_verified"], 1)
        self.assertEqual(card["status"], "open")
        # The answer of a verified card is queued for delivery as before.
        answered = core.answer_card(card["id"], choice="Publish now")
        self.assertEqual(answered["delivery_state"], "pending")
        self.assertEqual(answered["consent_recovery"], 0)
        self.assertEqual(answered["consent_cross_profile"], 0)

    def test_the_env_session_is_verified_without_passing_session(self):
        card, created = core.create_card(self.payload())
        self.assertTrue(created)
        self.assertEqual(card["session_id"], LONG_SESSION)

    def test_a_card_without_a_session_is_still_allowed(self):
        """A script or a job may post a card that needs no delivery."""
        os.environ.pop("HERMES_SESSION_ID", None)
        card, created = core.create_card(self.payload())
        self.assertTrue(created)
        self.assertEqual(card["session_id"], "")
        self.assertEqual(card["delivery_state"], "none")

    def test_a_profile_without_a_ledger_cannot_post_for_a_session(self):
        os.environ.pop("HERMES_SESSION_ID", None)
        with self.assertRaises(core.ValidationError) as caught:
            core.create_card(
                self.payload(
                    profile="missing",
                    session_id=LONG_SESSION,
                    consent_cross_profile=True,
                )
            )
        self.assertIn("does not exist", str(caught.exception))

    def test_an_unknown_profile_is_not_silently_accepted(self):
        card, created = core.create_card(self.payload(profile="agent", session_id=LONG_SESSION))
        self.assertTrue(created)
        self.assertEqual(card["profile"], "agent")

    def test_a_card_for_another_profile_needs_explicit_consent(self):
        saved = os.environ.pop("HERMES_SESSION_ID", "")
        try:
            with self.assertRaises(core.ValidationError) as caught:
                core.create_card(
                    self.payload(profile="other", session_id="local-" + "b" * 64)
                )
        finally:
            os.environ["HERMES_SESSION_ID"] = saved
        self.assertIn("consent", str(caught.exception))
        self.assertEqual(core.list_cards("all"), [])


class CloseAnsweredCardTests(unittest.TestCase):
    """An answered card that can never be delivered needs an honest exit."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        os.environ["MONO_FLOW_ROOT"] = self.tmp.name
        os.environ["MONO_FLOW_DB"] = str(self.root / "flow.db")
        os.environ["HERMES_SESSION_PROFILE"] = "agent"
        os.environ["HERMES_SESSION_ID"] = LONG_SESSION
        write_session_ledger(self.root, "agent", [LONG_SESSION])

    def tearDown(self):
        self.tmp.cleanup()
        for key in ("MONO_FLOW_ROOT", "MONO_FLOW_DB", "HERMES_SESSION_PROFILE", "HERMES_SESSION_ID", "MONO_FLOW_PROFILES_ROOT"):
            os.environ.pop(key, None)

    def undeliverable_card(self, question="Should I publish the re-cut now?"):
        card, _ = core.create_card({
            "question": question,
            "options": ["Publish now", "Wait until Friday"],
            "recommended": "Publish now",
            "recommendation_reason": "The file is already reviewed.",
            "context": "The re-cut is reviewed and the release is on Friday, so the question is about timing.",
        })
        core.answer_card(card["id"], text="Publish now")
        core.mark_undeliverable([card["id"]], "session_read_only — the target session has ended")
        return core.get_card(card["id"])

    def event_kinds(self, card_id):
        conn = core.connect()
        try:
            return [
                row[0]
                for row in conn.execute(
                    "SELECT kind FROM card_events WHERE card_id=? ORDER BY id", (card_id,)
                )
            ]
        finally:
            conn.close()

    def test_close_removes_the_card_from_the_undeliverable_audit_list(self):
        card = self.undeliverable_card()
        self.assertEqual(
            [item["id"] for item in core.audit()["delivery_undeliverable"]], [card["id"]]
        )
        closed = core.close_card(
            card["id"], "The session ended before the answer; verified in state.db."
        )
        self.assertTrue(closed["closed"])
        self.assertIsNotNone(closed["closed_at"])
        # Nothing about the answer or the honest delivery state is rewritten.
        self.assertEqual(closed["status"], "answered")
        self.assertEqual(closed["answer"], "Publish now")
        self.assertEqual(closed["answered_at"], card["answered_at"])
        self.assertEqual(closed["delivery_state"], "undeliverable")
        self.assertEqual(closed["delivery_error"], card["delivery_error"])
        # It leaves the audit list and the counts.
        self.assertEqual(core.audit()["delivery_undeliverable"], [])
        self.assertEqual(core.summary()["undeliverable_delivery"], 0)
        self.assertEqual(core.summary()["closed"], 1)
        # The whole history survives, with the close as its last row.
        self.assertEqual(
            self.event_kinds(card["id"]),
            ["created", "answered", "delivery_undeliverable", "closed"],
        )

    def test_a_closed_card_is_not_put_back_in_the_ping_queue(self):
        card = self.undeliverable_card()
        core.close_card(card["id"], "No session remains to deliver to.")
        self.assertEqual(core.claim_deliveries(), [])
        with self.assertRaises(core.ValidationError):
            core.retry_delivery(card["id"])
        retried = core.get_card(card["id"])
        self.assertEqual(retried["delivery_state"], "undeliverable")

    def test_a_pending_delivery_is_stopped_by_closing(self):
        card, _ = core.create_card({
            "question": "Should I publish the re-cut now?",
            "options": ["Publish now", "Wait until Friday"],
            "recommended": "Publish now",
            "recommendation_reason": "The file is already reviewed.",
            "context": "The re-cut is reviewed and the release is on Friday, so the question is about timing.",
        })
        core.answer_card(card["id"], text="Publish now")
        self.assertEqual([item["id"] for item in core.claim_deliveries()], [card["id"]])
        core.mark_delivery([card["id"]], False, "session_read_only")
        core.mark_undeliverable([card["id"]], "session_read_only — the target session has ended")
        # An answered card that is still pending must leave the queue too.
        conn = core.connect()
        conn.execute(
            "UPDATE cards SET delivery_state='pending', next_attempt_at=NULL WHERE id=?",
            (card["id"],),
        )
        conn.close()
        core.close_card(card["id"], "The card must not be pinged again; the session is gone.")
        self.assertEqual(core.claim_deliveries(), [])
        self.assertEqual(core.summary()["pending_delivery"], 0)

    def test_close_refuses_an_open_card(self):
        card, _ = core.create_card({
            "question": "Should I publish the re-cut now?",
            "options": ["Publish now", "Wait until Friday"],
            "recommended": "Publish now",
            "recommendation_reason": "The file is already reviewed.",
            "context": "The re-cut is reviewed and the release is on Friday, so the question is about timing.",
        })
        with self.assertRaises(core.ValidationError) as caught:
            core.close_card(card["id"], "Wrong path: the card is still open.")
        self.assertIn("dismiss", str(caught.exception))
        self.assertFalse(core.get_card(card["id"])["closed"])

    def test_close_refuses_a_delivered_card(self):
        card, _ = core.create_card({
            "question": "Should I publish the re-cut now?",
            "options": ["Publish now", "Wait until Friday"],
            "recommended": "Publish now",
            "recommendation_reason": "The file is already reviewed.",
            "context": "The re-cut is reviewed and the release is on Friday, so the question is about timing.",
        })
        core.answer_card(card["id"], text="Publish now")
        core.claim_deliveries()
        core.mark_delivery([card["id"]], True, "ws-delivery exit=0")
        with self.assertRaises(core.ValidationError):
            core.close_card(card["id"], "Already delivered, nothing to close.")

    def test_close_needs_a_reason(self):
        card = self.undeliverable_card()
        with self.assertRaises(core.ValidationError):
            core.close_card(card["id"], "")
        with self.assertRaises(core.ValidationError):
            core.close_card(card["id"], "card")
        self.assertFalse(core.get_card(card["id"])["closed"])

    def test_closing_twice_keeps_one_close_event(self):
        card = self.undeliverable_card()
        first = core.close_card(card["id"], "The session has ended and the answer cannot be reached.")
        second = core.close_card(card["id"], "Closed again by mistake.")
        self.assertEqual(first["closed_at"], second["closed_at"])
        self.assertEqual(second["close_reason"], first["close_reason"])
        self.assertEqual(self.event_kinds(card["id"]).count("closed"), 1)

    def test_closed_cards_are_listed_separately(self):
        card = self.undeliverable_card()
        core.close_card(card["id"], "The session ended before the answer; nothing more to do.")
        closed = core.list_cards("closed")
        self.assertEqual([item["id"] for item in closed], [card["id"]])
        self.assertTrue(closed[0]["closed"])
        self.assertEqual(core.list_cards("open"), [])

    def test_the_audit_list_matches_its_own_count(self):
        """A count that disagrees with the list below it hides a real card."""
        open_card, _ = core.create_card({
            "question": "Should I publish the re-cut now?",
            "options": ["Publish now", "Wait until Friday"],
            "recommended": "Publish now",
            "recommendation_reason": "The file is already reviewed.",
            "context": "The re-cut is reviewed and the release is on Friday, so the question is about timing.",
        })
        undeliverable = self.undeliverable_card("Should I publish the first draft now?")
        closed = self.undeliverable_card("Should I publish the second draft now?")
        core.close_card(closed["id"], "Already handled elsewhere; no delivery needed.")
        report = core.audit()
        self.assertEqual([item["id"] for item in report["delivery_undeliverable"]], [undeliverable["id"]])
        self.assertEqual(
            len(report["delivery_undeliverable"]),
            report["counts"]["undeliverable_delivery"],
        )
        self.assertEqual(report["counts"]["open"], 1)
        self.assertEqual(report["counts"]["closed"], 1)
        self.assertEqual([item["id"] for item in report["duplicates"]], [])
        self.assertTrue(open_card["id"])


class NoticeTests(unittest.TestCase):
    """A notice is a statement, not a question, and never needs a session."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["MONO_FLOW_ROOT"] = self.tmp.name
        os.environ["MONO_FLOW_DB"] = str(Path(self.tmp.name) / "flow.db")
        os.environ["HERMES_SESSION_PROFILE"] = "agent"
        os.environ["HERMES_SESSION_ID"] = ""

    def tearDown(self):
        self.tmp.cleanup()
        for key in ("MONO_FLOW_ROOT", "MONO_FLOW_DB", "HERMES_SESSION_PROFILE", "HERMES_SESSION_ID"):
            os.environ.pop(key, None)

    def test_a_notice_needs_no_session_and_is_listed_unread(self):
        notice, created = core.create_notice({
            "title": "Backup: the nightly copy has not run for two days",
            "body": "The archive job is active but wrote no files on 3-4 Dec.",
            "facts": ["Queue: nightly archive · 2 runs"],
            "action": "Nothing right now; I follow up 9 Dec.",
            "severity": "warning",
            "source": "Backup check",
        })
        self.assertTrue(created)
        self.assertTrue(notice["id"].startswith("n"))
        self.assertEqual(notice["profile"], "agent")
        self.assertTrue(notice["unread"])
        unread = core.list_notices("unread")
        self.assertEqual([item["id"] for item in unread], [notice["id"]])
        self.assertEqual(core.summary()["notices_unread"], 1)

    def test_a_question_belongs_in_a_card(self):
        with self.assertRaises(core.ValidationError) as caught:
            core.create_notice({"title": "Should I publish now?"})
        self.assertIn("card", str(caught.exception))

    def test_severity_is_strict(self):
        with self.assertRaises(core.ValidationError):
            core.create_notice({"title": "Something happened", "severity": "loud"})

    def test_read_and_archive(self):
        notice, _ = core.create_notice({"title": "The receipt is saved locally"})
        self.assertEqual(core.mark_notice_read(notice["id"]), 1)
        self.assertFalse(core.get_notice(notice["id"])["unread"])
        archived = core.archive_notice(notice["id"])
        self.assertIsNotNone(archived["archived_at"])
        self.assertEqual(core.list_notices("unread"), [])

    def test_a_repeated_dedupe_key_refreshes_instead_of_stacking(self):
        first, created = core.create_notice({
            "title": "The terminal watchdog is missing a receipt", "dedupe_key": "watchdog-1"
        })
        second, created_again = core.create_notice({
            "title": "The terminal watchdog is still missing a receipt", "dedupe_key": "watchdog-1"
        })
        self.assertTrue(created)
        self.assertFalse(created_again)
        self.assertEqual(first["id"], second["id"])
        self.assertEqual(len(core.list_notices("unread")), 1)
        self.assertEqual(core.list_notices("unread")[0]["title"], "The terminal watchdog is still missing a receipt")

    def test_flow_carries_notices(self):
        core.create_notice({"title": "A receipt without action"})
        flow = core.flow()
        self.assertEqual(len(flow["notices"]), 1)
        self.assertEqual(flow["counts"]["notices_unread"], 1)


class DeliveryLifecycleTests(unittest.TestCase):
    """Admission, confirmation, unknown outcome and the stale-delivery reaper."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        os.environ["MONO_FLOW_ROOT"] = self.tmp.name
        os.environ["MONO_FLOW_DB"] = str(self.root / "flow.db")
        os.environ["MONO_FLOW_PROFILES_ROOT"] = str(self.root / "profiles")
        os.environ["HERMES_SESSION_PROFILE"] = "agent"
        os.environ["HERMES_SESSION_ID"] = "session-test-1"
        os.environ["HERMES_SESSION_SOURCE"] = "desktop"
        write_session_ledger(self.root, "agent", ["session-test-1"])
        self.ledger = self.root / "profiles" / "agent" / "state.db"
        conn = sqlite3.connect(self.ledger)
        conn.execute(
            "CREATE TABLE IF NOT EXISTS messages (session_id TEXT, role TEXT, content TEXT, timestamp REAL)"
        )
        conn.commit()
        conn.close()
        self.card_id = core.create_card({
            "question": "Should I publish now?",
            "options": ["Publish now", "Wait until Friday"],
            "recommended": "Publish now",
            "recommendation_reason": "The file is already reviewed.",
            "context": "The file is reviewed and the release is on Friday, so the question is about timing.",
        })[0]["id"]
        core.answer_card(self.card_id, choice="Publish now")

    def tearDown(self):
        self.tmp.cleanup()
        for key in (
            "MONO_FLOW_ROOT",
            "MONO_FLOW_DB",
            "MONO_FLOW_PROFILES_ROOT",
            "HERMES_SESSION_PROFILE",
            "HERMES_SESSION_ID",
            "HERMES_SESSION_SOURCE",
        ):
            os.environ.pop(key, None)

    def test_admission_is_not_delivery_until_the_assistant_replies(self):
        core.claim_deliveries()
        core.mark_admission([self.card_id], "ws-delivery exit=0")
        self.assertEqual(core.get_card(self.card_id)["delivery_state"], "admitted")
        # No assistant has replied yet: the ack is not a receipt.
        self.assertEqual(core.confirm_admissions(), [])
        self.assertEqual(core.get_card(self.card_id)["delivery_state"], "admitted")
        conn = sqlite3.connect(self.ledger)
        conn.execute(
            "INSERT INTO messages(session_id, role, content, timestamp) VALUES(?,?,?,?)",
            ("session-test-1", "assistant", "Done.", time.time()),
        )
        conn.commit()
        conn.close()
        self.assertEqual(core.confirm_admissions(), [self.card_id])
        self.assertEqual(core.get_card(self.card_id)["delivery_state"], "delivered")

    def test_an_unknown_outcome_is_never_retried_automatically(self):
        core.claim_deliveries()
        core.mark_delivery_unknown([self.card_id], "outcome unknown")
        current = core.get_card(self.card_id)
        self.assertEqual(current["delivery_state"], "unknown")
        self.assertIsNone(current["next_attempt_at"])
        self.assertEqual(core.claim_deliveries(), [])
        report = core.audit()
        self.assertEqual([item["id"] for item in report["delivery_unknown"]], [self.card_id])
        self.assertFalse(report["ok"])

    def test_a_stale_delivering_row_is_put_back(self):
        core.claim_deliveries()
        conn = core.connect()
        conn.execute(
            "UPDATE cards SET last_delivery_at=? WHERE id=?",
            (time.time() - core.STALE_DELIVERING_SECONDS - 60, self.card_id),
        )
        conn.commit()
        conn.close()
        self.assertEqual(core.reap_stale_deliveries(), [self.card_id])
        self.assertEqual(core.get_card(self.card_id)["delivery_state"], "pending")

    def test_an_admitted_card_is_visible_in_audit_without_confirmation(self):
        core.claim_deliveries()
        core.mark_admission([self.card_id], "ws-delivery exit=0")
        current = core.get_card(self.card_id)
        self.assertEqual(current["delivery_state"], "admitted")
        report = core.audit()
        self.assertEqual(
            [item["id"] for item in report["delivery_admitted"]], [self.card_id]
        )
        self.assertEqual(report["attention"]["delivery_admitted"], 1)
        self.assertFalse(report["ok"])
        self.assertEqual(core.summary()["admitted_delivery"], 1)

    def test_a_silent_admission_returns_to_the_queue_after_the_timeout(self):
        core.claim_deliveries()
        core.mark_admission([self.card_id], "ws-delivery exit=0")
        conn = core.connect()
        conn.execute(
            "UPDATE cards SET last_delivery_at=? WHERE id=?",
            (time.time() - core.ADMISSION_CONFIRM_TIMEOUT - 10, self.card_id),
        )
        conn.commit()
        conn.close()
        self.assertEqual(core.confirm_admissions(watch_since=0), [])
        current = core.get_card(self.card_id)
        self.assertEqual(current["delivery_state"], "pending")
        self.assertEqual(current["delivery_attempts"], 1)
        self.assertIsNotNone(current["next_attempt_at"])
        self.assertIn("no confirmation", current["delivery_error"])

    def test_a_hopeless_admission_lands_in_unconfirmed_attention(self):
        core.claim_deliveries()
        core.mark_admission([self.card_id], "ws-delivery exit=0")
        conn = core.connect()
        conn.execute(
            "UPDATE cards SET last_delivery_at=?, delivery_attempts=? WHERE id=?",
            (
                time.time() - core.ADMISSION_CONFIRM_TIMEOUT - 10,
                core.ADMISSION_MAX_RETRIES + 1,
                self.card_id,
            ),
        )
        conn.commit()
        conn.close()
        self.assertEqual(core.confirm_admissions(watch_since=0), [])
        current = core.get_card(self.card_id)
        self.assertEqual(current["delivery_state"], "unconfirmed")
        self.assertIsNone(current["next_attempt_at"])
        report = core.audit()
        self.assertEqual(
            [item["id"] for item in report["delivery_unconfirmed"]], [self.card_id]
        )
        self.assertEqual(report["attention"]["delivery_unconfirmed"], 1)
        self.assertFalse(report["ok"])

    def test_an_admission_before_the_watch_is_only_visible_not_moved(self):
        core.claim_deliveries()
        core.mark_admission([self.card_id], "ws-delivery exit=0")
        conn = core.connect()
        conn.execute(
            "UPDATE cards SET last_delivery_at=? WHERE id=?",
            (time.time() - core.ADMISSION_CONFIRM_TIMEOUT - 10, self.card_id),
        )
        conn.commit()
        conn.close()
        self.assertEqual(core.confirm_admissions(watch_since=time.time()), [])
        current = core.get_card(self.card_id)
        self.assertEqual(current["delivery_state"], "admitted")
        report = core.audit()
        self.assertEqual(
            [item["id"] for item in report["delivery_admitted"]], [self.card_id]
        )

    def test_an_answered_card_without_a_session_is_visible_in_audit(self):
        saved = os.environ.pop("HERMES_SESSION_ID")
        try:
            orphan = core.create_card({
                "question": "The question without a session?",
                "options": ["Yes", "No"],
                "recommended": "Yes",
                "recommendation_reason": "There is only one reasonable path here.",
                "context": "The card is created without a session and can therefore never be pinged back.",
            })[0]["id"]
        finally:
            os.environ["HERMES_SESSION_ID"] = saved
        core.answer_card(orphan, choice="Yes")
        report = core.audit()
        ids = [item["id"] for item in report["delivery_never_queued"]]
        self.assertIn(orphan, ids)
        self.assertEqual(report["attention"]["delivery_never_queued"], 1)
        self.assertFalse(report["ok"])


class DefaultProfileFallbackTests(unittest.TestCase):
    def test_context_default_falls_back_to_default_profile(self):
        keys = (
            "HERMES_SESSION_PROFILE",
            "HERMES_PROFILE",
            "HERMES_HOME",
            "HERMES_SESSION_ID",
            "HERMES_SESSION_SOURCE",
            "MONO_FLOW_ROOT",
        )
        saved = {key: os.environ.get(key) for key in keys}
        with tempfile.TemporaryDirectory() as tmp:
            try:
                for key in keys:
                    os.environ.pop(key, None)
                # An isolated root has no active_profile record, so nothing from
                # the live host can decide the answer.
                os.environ["MONO_FLOW_ROOT"] = tmp
                profile, agent, session_id, source = core._context_default()
                self.assertEqual(profile, "default")
                self.assertEqual(agent, "default")
                self.assertEqual(session_id, "")
                self.assertEqual(source, "agent")
            finally:
                for key, value in saved.items():
                    if value is None:
                        os.environ.pop(key, None)
                    else:
                        os.environ[key] = value

    def test_the_recorded_active_profile_is_the_fallback(self):
        keys = (
            "HERMES_SESSION_PROFILE",
            "HERMES_PROFILE",
            "HERMES_HOME",
            "MONO_FLOW_ROOT",
        )
        saved = {key: os.environ.get(key) for key in keys}
        with tempfile.TemporaryDirectory() as tmp:
            try:
                for key in keys:
                    os.environ.pop(key, None)
                os.environ["MONO_FLOW_ROOT"] = tmp
                (Path(tmp) / "active_profile").write_text("agent\n", encoding="utf-8")
                self.assertEqual(core.active_profile(), "agent")
            finally:
                for key, value in saved.items():
                    if value is None:
                        os.environ.pop(key, None)
                    else:
                        os.environ[key] = value

    def test_the_root_home_is_default_even_with_another_saved_active_profile(self):
        keys = ("HERMES_SESSION_PROFILE", "HERMES_PROFILE", "HERMES_HOME", "MONO_FLOW_ROOT")
        saved = {key: os.environ.get(key) for key in keys}
        with tempfile.TemporaryDirectory() as tmp:
            try:
                for key in keys:
                    os.environ.pop(key, None)
                os.environ["MONO_FLOW_ROOT"] = tmp
                (Path(tmp) / "active_profile").write_text("agent\n", encoding="utf-8")
                os.environ["HERMES_HOME"] = tmp
                self.assertEqual(core.active_profile(), "default")
                self.assertEqual(core.profile_home("default"), Path(tmp))
                self.assertEqual(core.db_path(), Path(tmp) / "mono-flow" / "flow.db")
                # The session ledger of the default profile is the root state.db.
                self.assertEqual(core._state_db("default"), Path(tmp) / "state.db")
                self.assertEqual(core._state_db("agent"), Path(tmp) / "profiles" / "agent" / "state.db")
            finally:
                for key, value in saved.items():
                    if value is None:
                        os.environ.pop(key, None)
                    else:
                        os.environ[key] = value


class ProfileScopedStoreTests(unittest.TestCase):
    """The queue and the store belong to the active profile."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self._saved = {
            key: os.environ.get(key)
            for key in (
                "MONO_FLOW_ROOT",
                "MONO_FLOW_DB",
                "MONO_FLOW_PROFILES_ROOT",
                "HERMES_SESSION_PROFILE",
                "HERMES_PROFILE",
                "HERMES_SESSION_ID",
                "HERMES_SESSION_SOURCE",
            )
        }
        os.environ.pop("MONO_FLOW_DB", None)
        os.environ["MONO_FLOW_ROOT"] = str(self.root)
        os.environ.pop("MONO_FLOW_PROFILES_ROOT", None)
        os.environ["HERMES_SESSION_PROFILE"] = "agent"
        os.environ["HERMES_SESSION_ID"] = "session-a"
        os.environ["HERMES_SESSION_SOURCE"] = "desktop"
        write_session_ledger(self.root, "agent", ["session-a"])
        write_session_ledger(self.root, "other", ["session-o"])

    def tearDown(self):
        self.tmp.cleanup()
        for key, value in self._saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def payload(self, **overrides):
        data = {
            "question": "Is the profile-scoped card ready?",
            "options": ["Yes", "No"],
            "recommended": "Yes",
            "recommendation_reason": "The store belongs to one profile now.",
            "context": "The per-profile store and queue are the subject of this test card.",
        }
        data.update(overrides)
        return data

    def test_the_store_path_is_per_profile(self):
        self.assertEqual(
            core.db_path(), self.root / "profiles" / "agent" / "mono-flow" / "flow.db"
        )
        os.environ["HERMES_SESSION_PROFILE"] = "default"
        self.assertEqual(core.db_path(), self.root / "mono-flow" / "flow.db")

    def test_a_card_for_another_profile_lands_in_the_receiving_queue(self):
        with self.assertRaises(core.ValidationError) as caught:
            core.create_card(self.payload(profile="other", session_id="session-o"))
        self.assertIn("consent", str(caught.exception))
        card, created = core.create_card(
            self.payload(profile="other", session_id="session-o", consent_cross_profile=True)
        )
        self.assertTrue(created)
        self.assertEqual(card["profile"], "other")
        self.assertEqual(card["consent_cross_profile"], 1)
        self.assertEqual(card["session_verified"], 1)
        # The card is not in the posting profile's store...
        self.assertEqual(core.list_cards("open"), [])
        # ...it is in the receiving profile's own store, ready for its worker,
        # and naming that profile reads that store without a connection.
        self.assertEqual(
            [item["id"] for item in core.list_cards("open", profile="other")], [card["id"]]
        )

    def test_cross_profile_delivery_through_the_explicit_profile_api(self):
        card, _ = core.create_card(
            self.payload(profile="other", session_id="session-o", consent_cross_profile=True)
        )
        os.environ["HERMES_SESSION_PROFILE"] = "other"
        os.environ["HERMES_SESSION_ID"] = "session-o"
        core.answer_card(card["id"], choice="Yes")
        os.environ["HERMES_SESSION_PROFILE"] = "agent"
        os.environ["HERMES_SESSION_ID"] = "session-a"
        self.assertEqual(core.claim_deliveries(), [])
        self.assertEqual(
            [item["id"] for item in core.claim_deliveries(profile="other")], [card["id"]]
        )

    def test_a_cross_profile_card_is_answered_and_claimed_by_the_receiving_profile(self):
        card, _ = core.create_card(
            self.payload(profile="other", session_id="session-o", consent_cross_profile=True)
        )
        self.assertEqual(core.claim_deliveries(), [])
        os.environ["HERMES_SESSION_PROFILE"] = "other"
        os.environ["HERMES_SESSION_ID"] = "session-o"
        answered = core.answer_card(card["id"], choice="Yes")
        self.assertEqual(answered["status"], "answered")
        self.assertEqual(answered["delivery_state"], "pending")
        self.assertEqual(answered["answered_profile"], "other")
        self.assertEqual([item["id"] for item in core.claim_deliveries()], [card["id"]])

    def test_answering_a_card_of_another_profile_still_needs_consent(self):
        card, _ = core.create_card(
            self.payload(profile="other", session_id="session-o", consent_cross_profile=True)
        )
        # Another profile reading that store still cannot answer the card
        # without explicit cross-profile consent.
        os.environ["MONO_FLOW_DB"] = str(core.store_path("other"))
        with self.assertRaises(core.ValidationError) as caught:
            core.answer_card(card["id"], choice="Yes")
        self.assertIn("allow_cross_profile", str(caught.exception))
        answered = core.answer_card(card["id"], choice="Yes", allow_cross_profile=True)
        self.assertEqual(answered["status"], "answered")
        self.assertEqual(answered["consent_cross_profile"], 1)
        self.assertEqual(answered["answered_profile"], "agent")

    def test_recovery_consent_is_recorded_and_defaults_to_zero(self):
        card, _ = core.create_card(self.payload())
        plain = core.answer_card(card["id"], choice="Yes")
        self.assertEqual(plain["consent_recovery"], 0)
        self.assertEqual(plain["consent_recovery_via"], "")
        second, _ = core.create_card(self.payload(question="Allow a recovery run?"))
        consented = core.answer_card(
            second["id"], choice="Yes", via="desktop", allow_recovery=True
        )
        self.assertEqual(consented["consent_recovery"], 1)
        self.assertEqual(consented["consent_recovery_via"], "desktop")

    def test_recovery_consent_cannot_come_from_an_agent_answer(self):
        card, _ = core.create_card(self.payload())
        with self.assertRaises(core.ValidationError) as caught:
            core.answer_card(card["id"], choice="Yes", allow_recovery=True, via="cli")
        self.assertIn("recovery consent", str(caught.exception))
        # The card is still open: nothing was answered.
        self.assertEqual(core.get_card(card["id"])["status"], "open")

    def test_a_card_without_a_session_is_marked_unbound(self):
        os.environ["HERMES_SESSION_ID"] = ""
        card, _ = core.create_card(self.payload())
        self.assertTrue(card["unbound"])
        self.assertEqual(card["session_verified"], 0)
        self.assertEqual(card["session_id"], "")
        # The receiving side sees the same flag.
        self.assertTrue(core.get_card(card["id"])["unbound"])

    def test_an_unbound_flag_also_covers_a_cleared_session(self):
        card, _ = core.create_card(self.payload(session_id="session-a"))
        conn = core.connect()
        try:
            conn.execute(
                "UPDATE cards SET status='answered', session_id='', session_unbound=0, "
                "delivery_state='none' WHERE id=?",
                (card["id"],),
            )
        finally:
            conn.close()
        self.assertTrue(core.get_card(card["id"])["unbound"])

    def test_a_profile_name_is_never_a_path(self):
        for bad in ("../profiles/other", "other/../x", "/tmp/x", "..", "a b", "."):
            with self.assertRaises(core.ValidationError, msg=bad) as caught:
                core.create_card(
                    self.payload(
                        profile=bad, session_id="session-o", consent_cross_profile=True
                    )
                )
            self.assertIn("plain profile name", str(caught.exception))

    def test_named_profile_apis_never_join_a_path(self):
        escape_name = f"../../mf-escape-{os.getpid()}"
        escaped = (self.root / "profiles" / escape_name).resolve()
        self.assertFalse(escaped.exists())
        with self.assertRaises(core.ValidationError):
            core.list_cards("open", profile=escape_name)
        with self.assertRaises(core.ValidationError):
            core.claim_deliveries(profile=escape_name)
        with self.assertRaises(core.ValidationError):
            core.session_db_path("../../x")
        self.assertFalse(escaped.exists())

    def test_cross_profile_consent_must_be_boolean_true(self):
        with self.assertRaises(core.ValidationError) as caught:
            core.create_card(
                self.payload(
                    profile="other", session_id="session-o", consent_cross_profile="false"
                )
            )
        self.assertIn("consent", str(caught.exception))

    def test_a_cross_profile_card_cannot_carry_a_picture(self):
        with self.assertRaises(core.ValidationError) as caught:
            core.create_card(
                self.payload(
                    profile="other",
                    session_id="session-o",
                    consent_cross_profile=True,
                    image_path="pic.png",
                )
            )
        self.assertIn("picture", str(caught.exception))

    def test_a_cross_profile_card_without_its_own_session_names_the_reason(self):
        with self.assertRaises(core.ValidationError) as caught:
            core.create_card(self.payload(profile="other", consent_cross_profile=True))
        self.assertIn("own session_id", str(caught.exception))


class ChildEnvTests(unittest.TestCase):
    """A delivery child must not inherit the launcher's credentials."""

    def test_secrets_and_launcher_session_never_reach_the_child(self):
        secrets = {
            "BWS_ACCESS_TOKEN": "bws-secret",
            "OPENAI_API_KEY": "sk-test",
            "ANTHROPIC_API_KEY": "sk-ant-test",
            "GITHUB_TOKEN": "ghp_test",
            "EMAIL_LUMI_PASSWORD": "mail-secret",
            "HERMES_SESSION_ID": "session-launcher",
            "HERMES_SESSION_PROFILE": "launcher",
            "HERMES_SESSION_KEY": "session-key",
        }
        with mock_env(secrets):
            env = core.child_env("agent")
        for key in secrets:
            self.assertNotIn(key, env, f"{key} leaked into the delivery child")
        self.assertEqual(env["HERMES_HOME"], str(core.profile_home("agent")))
        self.assertEqual(env["HERMES_PROFILE"], "agent")
        self.assertEqual(env["HERMES_QUIET"], "1")
        self.assertIn("PATH", env)
        self.assertEqual(env.get("MONO_FLOW_DB"), os.environ.get("MONO_FLOW_DB"))

    def test_two_profiles_get_two_profile_homes(self):
        with mock_env({"HERMES_HOME": "/tmp/launcher-home"}):
            first = core.child_env("alpha")
            second = core.child_env("beta")
        self.assertNotEqual(first["HERMES_HOME"], second["HERMES_HOME"])
        self.assertEqual(first["HERMES_PROFILE"], "alpha")
        self.assertEqual(second["HERMES_PROFILE"], "beta")
        self.assertEqual(first["HERMES_HOME"], str(core.profile_home("alpha")))
        self.assertEqual(second["HERMES_HOME"], str(core.profile_home("beta")))


class _mock_env:
    """Set environment keys for one block and restore exactly afterwards."""

    def __init__(self, values: dict[str, str]):
        self.values = values
        self.saved: dict[str, str | None] = {}

    def __enter__(self):
        for key, value in self.values.items():
            self.saved[key] = os.environ.get(key)
            os.environ[key] = value
        return self

    def __exit__(self, *exc):
        for key, value in self.saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        return False


def mock_env(values: dict[str, str]) -> _mock_env:
    return _mock_env(values)


class LegacyStoreMigrationTests(unittest.TestCase):
    """A legacy shared store can be imported once, profile by profile."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self._saved = {
            key: os.environ.get(key)
            for key in ("MONO_FLOW_ROOT", "MONO_FLOW_DB", "MOSO_UNUSED", "HERMES_SESSION_PROFILE", "HERMES_SESSION_ID")
        }
        os.environ.pop("MONO_FLOW_DB", None)
        os.environ["MONO_FLOW_ROOT"] = str(self.root)
        os.environ["HERMES_SESSION_PROFILE"] = "agent"
        os.environ["HERMES_SESSION_ID"] = ""
        write_session_ledger(self.root, "agent", ["session-a"])
        write_session_ledger(self.root, "other", ["session-o"])
        self.legacy = self.root / "legacy-flow.db"
        os.environ["MONO_FLOW_DB"] = str(self.legacy)
        self.agent_card, _ = core.create_card(
            {
                "question": "Is the legacy card imported?",
                "options": ["Yes", "No"],
                "recommended": "Yes",
                "recommendation_reason": "It belongs to the agent profile.",
                "context": "A legacy shared store holds rows of two profiles in this test.",
            }
        )
        legacy = sqlite3.connect(self.legacy)
        legacy.row_factory = sqlite3.Row
        row = dict(legacy.execute("SELECT * FROM cards WHERE id=?", (self.agent_card["id"],)).fetchone())
        row.update(
            id="cother0000001",
            profile="other",
            session_id="session-o",
            dedupe_key="legacy-other",
            consent_cross_profile=1,
            session_unbound=0,
        )
        cols = list(row)
        legacy.execute(
            f"INSERT INTO cards({','.join(cols)}) VALUES({','.join('?' * len(cols))})",
            [row[name] for name in cols],
        )
        legacy.commit()
        legacy.close()
        os.environ.pop("MONO_FLOW_DB", None)

    def tearDown(self):
        self.tmp.cleanup()
        for key, value in self._saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def test_only_the_active_profiles_rows_are_imported(self):
        copied = core.migrate_store(self.legacy)
        self.assertEqual(copied["cards"], 1)
        self.assertEqual([card["id"] for card in core.list_cards("open")], [self.agent_card["id"]])
        self.assertEqual(copied["events"], 1)
        # Idempotent: a second import copies nothing new.
        again = core.migrate_store(self.legacy)
        self.assertEqual(again["cards"], 0)
        self.assertEqual(again["notices"], 0)

    def test_the_profile_store_is_the_default_target(self):
        core.migrate_store(self.legacy)
        self.assertTrue(
            (self.root / "profiles" / "agent" / "mono-flow" / "flow.db").is_file()
        )


class RecoverCardConsentTests(unittest.TestCase):
    """recover-card.py spends nothing without explicit operator consent."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self._saved = {
            key: os.environ.get(key)
            for key in (
                "MONO_FLOW_ROOT",
                "MONO_FLOW_DB",
                "MONO_FLOW_PROFILES_ROOT",
                "HERMES_SESSION_PROFILE",
                "HERMES_SESSION_ID",
                "HERMES_SESSION_SOURCE",
            )
        }
        os.environ.pop("MONO_FLOW_DB", None)
        os.environ.pop("MONO_FLOW_PROFILES_ROOT", None)
        os.environ["MONO_FLOW_ROOT"] = str(self.root)
        os.environ["HERMES_SESSION_PROFILE"] = "agent"
        os.environ["HERMES_SESSION_ID"] = "session-a"
        os.environ["HERMES_SESSION_SOURCE"] = "desktop"
        write_session_ledger(self.root, "agent", ["session-a"])
        card, _ = core.create_card(
            {
                "question": "Should the recovery run proceed?",
                "options": ["Yes", "No"],
                "recommended": "Yes",
                "recommendation_reason": "The answer arrived after the session ended.",
                "context": "The session ended before the answer could be delivered, so a recovery is needed.",
            }
        )
        self.card_id = card["id"]
        core.answer_card(self.card_id, choice="Yes", via="desktop")
        # The operator tool is for a card that already failed delivery; a card
        # still in the queue is the worker's and is refused.
        conn = core.connect()
        try:
            conn.execute(
                "UPDATE cards SET delivery_state='undeliverable', updated_at=? WHERE id=?",
                (core.now(), self.card_id),
            )
        finally:
            conn.close()

    def tearDown(self):
        self.tmp.cleanup()
        for key, value in self._saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def _run(self, argv, mode="ok"):
        import contextlib
        import importlib.util
        import io
        from unittest import mock as _mock

        script = ROOT / "scripts" / "recover-card.py"
        spec = importlib.util.spec_from_file_location("recover_card", script)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        calls = {"recover": 0}

        class FakeDeliver:
            @staticmethod
            def _recover(profile, session_id, prompt):
                calls["recover"] += 1
                if mode == "fail":
                    return 1, "RECOVERY_FAILED"
                return 0, "RECOVERY_OK c1234567890ab"

            @staticmethod
            def _notify(text, profile=""):
                return None

        out = io.StringIO()
        err = io.StringIO()
        with _mock.patch.object(sys, "argv", [str(script)] + argv), \
             _mock.patch.object(module, "_load_deliver_ws", lambda: FakeDeliver), \
             contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = module.main()
        return rc, err.getvalue(), calls

    def test_refuses_without_explicit_consent(self):
        rc, err, calls = self._run(["--card", self.card_id])
        self.assertEqual(rc, 2)
        self.assertIn("consent", err)
        self.assertEqual(calls["recover"], 0)
        card = core.get_card(self.card_id)
        self.assertEqual(card["consent_recovery"], 0)

    def test_refuses_a_card_still_owned_by_the_delivery_queue(self):
        live, _ = core.create_card(
            {
                "question": "Should the queued recovery run proceed?",
                "options": ["Yes", "No"],
                "recommended": "Yes",
                "recommendation_reason": "The answer is waiting for its delivery attempt.",
                "context": "The session ended before the answer could be delivered, so a recovery is needed.",
            }
        )
        core.answer_card(live["id"], choice="Yes", via="desktop")
        rc, err, calls = self._run(["--card", live["id"], "--consent-recovery"])
        self.assertEqual(rc, 2)
        self.assertIn("queue owns", err)
        self.assertEqual(calls["recover"], 0)
        self.assertEqual(core.get_card(live["id"])["consent_recovery"], 0)

    def test_refuses_a_closed_card(self):
        conn = core.connect()
        try:
            conn.execute(
                "UPDATE cards SET closed_at=?, close_reason='closed by hand' WHERE id=?",
                (core.now(), self.card_id),
            )
        finally:
            conn.close()
        rc, err, calls = self._run(["--card", self.card_id, "--consent-recovery"])
        self.assertEqual(rc, 2)
        self.assertIn("closed", err)
        self.assertEqual(calls["recover"], 0)

    def test_refuses_an_unbound_card(self):
        os.environ["HERMES_SESSION_ID"] = ""
        unbound, _ = core.create_card(
            {
                "question": "Is this unbound question recoverable?",
                "options": ["Yes", "No"],
                "recommended": "Yes",
                "recommendation_reason": "It has no session.",
                "context": "An unbound card has no session to deliver an answer into.",
            }
        )
        core.answer_card(unbound["id"], choice="Yes", via="desktop")
        rc, err, calls = self._run(["--card", unbound["id"], "--consent-recovery"])
        self.assertEqual(rc, 2)
        self.assertIn("unbound", err)
        self.assertEqual(calls["recover"], 0)

    def test_failure_restores_state_and_reverts_consent(self):
        rc, err, calls = self._run(
            ["--card", self.card_id, "--consent-recovery"], mode="fail"
        )
        self.assertEqual(rc, 1)
        self.assertEqual(calls["recover"], 1)
        card = core.get_card(self.card_id)
        self.assertEqual(card["delivery_state"], "undeliverable")
        self.assertEqual(card["consent_recovery"], 0)
        self.assertEqual(card["consent_recovery_via"], "")
        conn = core.connect()
        try:
            kinds = [
                row[0]
                for row in conn.execute(
                    "SELECT kind FROM card_events WHERE card_id = ? ORDER BY id",
                    (self.card_id,),
                ).fetchall()
            ]
        finally:
            conn.close()
        self.assertIn("recovery_failed", kinds)
        self.assertNotIn("delivery_recovered", kinds)

    def test_no_update_keeps_the_card_open_with_its_own_event(self):
        rc, err, calls = self._run(
            ["--card", self.card_id, "--consent-recovery", "--no-update"]
        )
        self.assertEqual(rc, 0, err)
        card = core.get_card(self.card_id)
        self.assertEqual(card["delivery_state"], "undeliverable")
        self.assertEqual(card["consent_recovery"], 0)
        conn = core.connect()
        try:
            kinds = [
                row[0]
                for row in conn.execute(
                    "SELECT kind FROM card_events WHERE card_id = ? ORDER BY id",
                    (self.card_id,),
                ).fetchall()
            ]
        finally:
            conn.close()
        self.assertIn("recovery_no_update", kinds)
        self.assertNotIn("recovery_failed", kinds)

    def test_a_reaped_operator_claim_reverts_consent(self):
        conn = core.connect()
        try:
            conn.execute(
                "UPDATE cards SET delivery_state='delivering', consent_recovery=1, "
                "consent_recovery_via='operator', last_delivery_at=? WHERE id=?",
                (core.now() - 3600, self.card_id),
            )
        finally:
            conn.close()
        reaped = core.reap_stale_deliveries()
        self.assertEqual(reaped, [self.card_id])
        card = core.get_card(self.card_id)
        self.assertEqual(card["delivery_state"], "undeliverable")
        self.assertEqual(card["consent_recovery"], 0)
        self.assertEqual(card["consent_recovery_via"], "")

    def test_an_old_schema_store_is_migrated_before_consent_is_written(self):
        conn = sqlite3.connect(core.db_path())
        try:
            conn.execute("ALTER TABLE cards DROP COLUMN session_unbound")
            conn.execute("ALTER TABLE cards DROP COLUMN consent_recovery_via")
            conn.execute("UPDATE meta SET value='5' WHERE key='schema_version'")
            conn.commit()
        finally:
            conn.close()
        rc, err, calls = self._run(["--card", self.card_id, "--consent-recovery"])
        self.assertEqual(rc, 0, err)
        self.assertEqual(calls["recover"], 1)
        self.assertEqual(core.get_card(self.card_id)["delivery_state"], "delivered")

    def test_consent_is_recorded_when_the_operator_confirms(self):
        rc, err, calls = self._run(["--card", self.card_id, "--consent-recovery"])
        self.assertEqual(rc, 0, err)
        self.assertEqual(calls["recover"], 1)
        card = core.get_card(self.card_id)
        self.assertEqual(card["consent_recovery"], 1)
        self.assertEqual(card["consent_recovery_via"], "operator")

        conn = core.connect()
        try:
            kinds = [
                row[0]
                for row in conn.execute(
                    "SELECT kind FROM card_events WHERE card_id = ? ORDER BY id",
                    (self.card_id,),
                ).fetchall()
            ]
        finally:
            conn.close()
        self.assertIn("recovery_consent", kinds)


if __name__ == "__main__":
    unittest.main()
