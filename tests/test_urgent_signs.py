"""Replies that need a doctor get told so. All wording is invented."""

import copy
from datetime import timedelta
import unittest
from unittest import mock

from tests.test_feedback_routing import Fixture as RoutingFixture, plain
from tests.test_post_workout_review import NOW, FakeAPI, MemoryStore, approval, workout
from trainer.checkin_replies import ReplyError, close, open_replies
from trainer.post_workout_review import consume_replies, deliver, tick
from trainer.urgent_signs import LEVELS, STILL_STANDS, urgent_message, urgent_signs


class SignTests(unittest.TestCase):
    def test_urgent_wording_is_flagged_at_its_level(self):
        for level, texts in {
            "emergency": (
                "I had chest pain and nearly fainted halfway through",
                "Chest felt tight on the hill",
                "Pain in my chest on the last set",
                "I almost passed out on deadlifts",
                "Couldn’t catch my breath even after stopping",
                "No knee pain but my chest hurt",
                "No pain until my chest got tight",
                "Lost control of my bladder",
                "Dizzy, then my chest hurt",
            ),
            "today": (
                "My knee popped, it's swollen and I can't put weight on it",
                "My knee popped. Now it's swelling",
                "Heard a pop in my hamstring",
                "I think I tore my left hamstring",
                "Hit my head on the rack",
                "my pee is dark brown",
                "Shoulder pain 9/10",
            ),
            "before_training": (
                "Got really dizzy after squats",
                "Heart was racing long after I stopped",
                "Some shortness of breath today",
            ),
        }.items():
            for text in texts:
                with self.subTest(text):
                    self.assertEqual((urgent_signs(text) or {}).get("level"), level)

    def test_ordinary_replies_are_not_flagged(self):
        for text in (
            "No chest pain, no dizziness",
            "Never felt dizzy or lightheaded",
            "Didn't have any chest pain or trouble breathing",
            "Chest press felt strong",
            "Chest is sore from bench",
            "Out of breath but good",
            "Heart rate was high, 165",
            "Passed out on the couch after",
            "That workout killed me",
            "Broke my squat PR",
            "Tore through the workout",
            "Effort 9/10, knee fine",
            "Knee feels 10/10",
            "Wrist did pop up with a 1/10 pain",
            "no swelling, wrist popped once like it always does",
            "Legs so sore I can barely walk",
            "Session was 9/10, no pain",
            "Hip pain 3/10",
            "",
            None,
        ):
            with self.subTest(text):
                self.assertIsNone(urgent_signs(text))

    def test_messages_read_as_sentences(self):
        def message(text):
            return urgent_message(urgent_signs(text))

        self.assertEqual(
            message("Chest pain during squats"),
            "Stop there for today. Chest pain or pressure isn't something to train"
            " through. If it's still going, call 911. If it's passed, talk to a doctor"
            " before the next session.",
        )
        self.assertIn(
            "Chest pain or pressure and trouble breathing aren't something",
            message("Chest pain and I can't breathe"),
        )
        self.assertIn("Possible stroke signs aren't", message("My speech was slurred"))
        for level in LEVELS:
            text = urgent_message({"level": level, "signs": ["a sign"]})
            self.assertNotIn("{", text)

    def test_missing_apostrophe_still_counts(self):
        for text, level in (
            ("cant breathe", "emergency"),
            ("couldnt catch my breath", "emergency"),
            ("cant put weight on my ankle", "today"),
        ):
            with self.subTest(text):
                self.assertEqual(urgent_signs(text)["level"], level)


class ReplyTests(RoutingFixture, unittest.TestCase):
    TEXT = "I had chest pain and nearly fainted"

    def pending(self):
        return {k for k, e in self.state["outbox"].items() if e["status"] == "pending"}

    def assert_only_urgent(self, before, mid):
        self.assertEqual(self.pending() - before, {"urgent:" + mid})

    def test_plain_message_is_saved_but_answered_only_with_urgent(self):
        self.run_session()
        sid = next(iter(self.state["sessions"]))
        before, msg = self.pending(), plain(5, self.TEXT)
        consume_replies(self.state, [msg], NOW + timedelta(minutes=6))
        self.assert_only_urgent(before, msg["id"])
        self.assertEqual(self.state["sessions"][sid]["feedback"][0]["text"], self.TEXT)

    def test_reply_to_the_checkin_is_answered_only_with_urgent(self):
        self.run_session()
        event = next(e for e in self.state["outbox"].values() if e.get("message_id"))
        before, msg = self.pending(), plain(5, self.TEXT, parent=event["message_id"])
        consume_replies(self.state, [msg], NOW + timedelta(minutes=6))
        self.assert_only_urgent(before, msg["id"])

    def test_lines_sent_together_share_the_urgent_answer(self):
        self.run_session()
        before = self.pending()
        first, second = plain(5, "Felt rough"), plain(6, self.TEXT)
        consume_replies(self.state, [first, second], NOW + timedelta(minutes=7))
        self.assert_only_urgent(before, second["id"])

    def test_chat_that_matches_no_checkin_is_answered_and_kept(self):
        msg = plain(5, self.TEXT)
        consume_replies(self.state, [msg], NOW + timedelta(minutes=6))
        self.assert_only_urgent(set(), msg["id"])
        listed = open_replies(self.state, {}, NOW + timedelta(minutes=7))
        self.assertEqual(listed["urgent"], 1)
        self.assertEqual(listed["replies"][0]["unassigned_reason"], "urgent")
        # Reading the same message again changes nothing.
        saved = copy.deepcopy(self.state)
        consume_replies(self.state, [msg], NOW + timedelta(minutes=8))
        self.assertEqual(self.state, saved)

    def test_other_people_are_ignored(self):
        consume_replies(self.state, [plain(5, self.TEXT, author="sam")], NOW)
        self.assertEqual(self.state["outbox"], {})

    def test_held_message_is_listed_while_the_question_is_open(self):
        self.run_session()
        self.lift_session()
        msg = plain(200, self.TEXT)
        now = NOW + timedelta(minutes=201)
        consume_replies(self.state, [msg], now)
        self.assertIn("urgent:" + msg["id"], self.state["outbox"])
        listed = open_replies(self.state, {}, now)
        self.assertEqual([r["message_id"] for r in listed["replies"]], [msg["id"]])

    def test_urgent_is_listed_first_and_needs_a_note_to_close(self):
        self.run_session()
        msgs = [plain(5, self.TEXT), plain(6, "Legs tired")]
        now = NOW + timedelta(minutes=7)
        consume_replies(self.state, msgs, now)
        listed = open_replies(self.state, {}, now)["replies"]
        self.assertEqual(listed[0]["message_id"], msgs[0]["id"])
        with self.assertRaises(ReplyError):
            close(self.state, {}, [msgs[0]["id"]], "nothing_needed", None, now)
        close(self.state, {}, [msgs[0]["id"]], "nothing_needed", "Seen; cleared", now)


class DeliveryTests(unittest.TestCase):
    def test_urgent_goes_first_and_ignores_quiet_hours(self):
        store, api = mock.Mock(), FakeAPI()
        state = {"cursor": "0", "quiet_start": 0, "quiet_end": 24, "sessions": {}}
        event = {"status": "pending", "proactive": False, "phase": "post"}
        state["outbox"] = {
            f"ack:{n}": {**event, "content": "Saved", "nonce": str(n)} for n in range(4)
        }
        state["outbox"]["urgent:9"] = {
            **event,
            "content": "Stop",
            "nonce": "9",
            "urgent": True,
        }
        deliver(state, api, store, NOW, "UTC")
        self.assertEqual([e["content"] for e in api.sent], ["Stop"])
        state["quiet_start"], state["quiet_end"] = 24, 0
        state["outbox"]["urgent:9"]["status"] = "pending"
        deliver(state, api, store, NOW, "UTC")
        self.assertEqual(api.sent[1]["content"], "Stop")

    def test_a_later_message_does_not_get_an_ordinary_acknowledgement(self):
        fixture = RoutingFixture()
        fixture.setUp()
        fixture.run_session()
        store = MemoryStore(fixture.state, [workout()], approval())
        api = FakeAPI()
        api.history = [plain(5, ReplyTests.TEXT), plain(7, "Feeling ok now")]
        for m in api.history:
            m.setdefault("timestamp", (NOW + timedelta(minutes=5)).isoformat())
        tick(store, api, NOW + timedelta(minutes=10))
        replies = [e["content"] for e in api.sent if not e.get("proactive")]
        self.assertTrue(replies[0].startswith("Stop there for today."))
        self.assertEqual(replies[1:], [STILL_STANDS])


if __name__ == "__main__":
    unittest.main()
