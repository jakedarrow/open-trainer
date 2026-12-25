"""Closing check-in replies, and spotting possible pain. All wording is invented."""

import contextlib
import copy
from datetime import datetime, timedelta, timezone
import io
import unittest
from unittest import mock

from trainer.checkin_replies import ReplyError, close, open_replies, reopen
from trainer.commands import replies as cli
from trainer.discord_checkins import STATE_KEY
from trainer.pain_mentions import check, pain_mentions
from trainer.trainer_metrics import compact_feedback

NOW = datetime(2026, 11, 28, 18, 0, tzinfo=timezone.utc)


def found(text):
    return [(m["side"], m["part"]) for m in pain_mentions(text)]


class PainMentionTests(unittest.TestCase):
    def test_replies_that_are_not_pain(self):
        for text in (
            "No knee drama",
            "No shoulder or hip drama. Felt strong.",
            "no pain no issues",
            "No pain, no issues!",
            "No shoulder, left knee or wrist pain",
            "Zero issues!",
            "0/10 pain across the board. 5/10 effort",
            "Wrist zero out of ten",
            "Hip pain 0/10",
            "Hip pain: none",
            "I didn't have any hip or knee pain",
            "Doesn’t hurt at all now",
            "My wrist and left hip had no issues during.",
            "Totally pain-free",
            "I had to tweak the order because the rack was taken",
            "Leg curls were hard, back squat felt great",
            "Happy to be back, sore in a good way",
            "Quads are sore",
            "No pain, stiffness or soreness in my hip",
            "No pain and no issues",
            "No knee or hip pain, went until dark",
            "Effort 7/10, legs tired",
            "Low effort, watch said 2/10",
            "Came back to squats after a week off, all good",
            "Skipped it, I have a cold",
            "7/10",
            "",
        ):
            with self.subTest(text):
                self.assertEqual(found(text), [])

    def test_replies_that_may_be_pain(self):
        for text, expected in (
            ("My left wrist hurt on the last set", [("left", "wrist")]),
            ("Neck was a bit stiff after rows", [(None, "neck")]),
            ("felt a 2/10 in my right hip on lunges", [("right", "hip")]),
            ("a one out of ten in my right hip after lunges", [("right", "hip")]),
            ("Hip is a .5/10", [(None, "hip")]),
            ("Right hip pinched a little at the bottom", [("right", "hip")]),
            ("lower back is tight", [(None, "lower back")]),
            ("My back had a twinge on deadlifts", [(None, "back")]),
            ("Tweaked my hamstring sprinting", [(None, "hamstring")]),
            ("Chest felt tight on the hill", [(None, "chest")]),
            ("Something hurts when I run", [(None, None)]),
            # Denied for one part, not another.
            ("No knee pain but my wrist aches", [(None, "wrist")]),
            ("No knee pain, just a twinge in my left hip", [("left", "hip")]),
            ("No knee pain and my wrist hurt", [(None, "wrist")]),
            ("Knee 0/10, wrist 2/10", [(None, "wrist")]),
            ("Didn't do dips, shoulder pain", [(None, "shoulder")]),
            ("Couldn't press because my shoulder hurt", [(None, "shoulder")]),
            ("Not much wrist pain", [(None, "wrist")]),
            ("No wrist pain until the last set", [(None, "wrist")]),
            (
                "Left knee and right hip ached",
                [("left", "knee"), ("right", "hip")],
            ),
            # A denial or a zero never answers for the next statement.
            ("Knee 0/10, wrist hurt on rows", [(None, "wrist")]),
            ("Hip pain 0/10 in the run and my knee hurt after", [(None, "knee")]),
            ("Pain 0/10 in hip, left wrist ached", [("left", "wrist")]),
            ("No, my shoulder hurt on the press", [(None, "shoulder")]),
            ("No, left knee pain", [("left", "knee")]),
            ("No my shoulder hurt", [(None, "shoulder")]),
            ("No knee pain, sore wrist", [(None, "wrist")]),
            ("No pain, tight hip flexor", [(None, "hip flexor")]),
            ("no issues with knee, pain in hip", [(None, "hip")]),
            ("My knee is fine with pain in my hip", [(None, "hip")]),
            ("Hip pain was zero until the last mile", [(None, "hip")]),
            ("Hip pain 0/10 until mile 3", [(None, "hip")]),
            ("My hip isn't pain-free", [(None, "hip")]),
            ("effort 7/10 with knee at 3/10", [(None, "knee")]),
            ("knee 3/10 with low effort", [(None, "knee")]),
            ("both hips hurt", [("left", "hip"), ("right", "hip")]),
            ("my feet hurt", [("left", "foot"), ("right", "foot")]),
            # The exercise is not the body part.
            ("wrist hurts on shoulder press", [(None, "wrist")]),
        ):
            with self.subTest(text):
                self.assertEqual(found(text), expected)

    def test_each_mention_is_compared_with_the_tracker(self):
        records = {
            "hip": {"region": "hip", "side": "left", "phase": "rebuild"},
            "wrist": {"region": "wrist_joint", "side": "right", "phase": "cleared"},
            "shin": {"region": "shin", "side": None, "phase": "protect"},
            "low": {"region": "back", "side": None, "phase": "protect"},
            "foot": {"region": "feet", "side": None, "phase": "protect"},
        }
        for text, status, extra in (
            ("left hip hurts", "tracked", ["hip"]),
            ("hip hurts", "tracked", ["hip"]),
            ("right hip hurts", "untracked", []),
            ("right wrist hurts", "untracked", ["wrist"]),
            ("shin hurts", "tracked", ["shin"]),
            ("my back hurts", "tracked", ["low"]),
            ("lower back hurts", "tracked", ["low"]),
            ("left foot hurts", "tracked", ["foot"]),
            ("left knee hurts", "untracked", []),
            ("it hurts", "unclear", None),
        ):
            with self.subTest(text):
                (m,) = check(text, records)
                self.assertEqual(m["status"], status)
                self.assertEqual(
                    m.get("concern_ids", m.get("cleared_concern_ids")), extra
                )

    def test_both_sides_need_a_concern_each(self):
        records = {"hip": {"region": "hip", "side": "left", "phase": "rebuild"}}
        self.assertEqual(
            [(m["side"], m["status"]) for m in check("both hips hurt", records)],
            [("left", "tracked"), ("right", "untracked")],
        )


def reply(mid, text, **extra):
    return {
        "message_id": mid,
        "text": text,
        "phase": "post",
        "received_at": "2026-11-01T20:00:00+00:00",
        **extra,
    }


def review():
    def session(*feedback):
        return {
            "kind": "lift",
            "local_day": "2026-11-01",
            "end_time": "2026-11-01T19:00:00+00:00",
            "review_status": "ready_for_coach_review",
            "feedback": list(feedback),
        }

    return {
        "sessions": {
            "a": session(reply("101", "No issues"), reply("103", "both felt fine")),
            "b": session(reply("103", "both felt fine")),
            "c": session(reply("102", "Left wrist hurt on rows")),
            "quiet": session(),
        },
        "plain_feedback": {
            "unassigned": {
                "104": {"text": "add a warm-up timer?", "reason": "undone"},
                "105": {
                    "text": "fine",
                    "reason": "awaiting_clarification",
                    "question_id": "q",
                },
            },
            "questions": {
                "q": {"status": "open", "asked_at": "2026-11-27T18:00:00+00:00"}
            },
        },
    }


class ReplyTests(unittest.TestCase):
    def setUp(self):
        self.review = review()

    def open_ids(self):
        listed = open_replies(self.review, {}, NOW)
        return [r["message_id"] for r in listed["replies"]]

    def close(self, *ids, outcome="nothing_needed", note=None):
        return close(self.review, {}, ids, outcome, note, NOW)

    def test_list_shows_each_open_message_once_newest_first(self):
        result = open_replies(self.review, {}, NOW, limit=3)
        self.assertEqual(
            [r["message_id"] for r in result["replies"]], ["104", "103", "102"]
        )
        self.assertEqual((result["open"], result["truncated"]), (4, True))
        self.assertEqual(result["replies"][0]["unassigned_reason"], "undone")
        self.assertEqual(
            [s["session_id"] for s in result["replies"][1]["sessions"]], ["a", "b"]
        )
        self.assertEqual(
            result["replies"][2]["possible_pain"][0]["status"], "untracked"
        )

    def test_close_covers_every_copy_and_notes_and_reopen_undoes_it(self):
        before = copy.deepcopy(self.review)
        self.close("103")
        self.close("104", outcome="added_to_backlog", note="Warm-up timer")
        self.assertEqual(self.open_ids(), ["102", "101"])
        for sid in "ab":
            self.assertEqual(
                self.review["sessions"][sid]["feedback"][-1]["handled"],
                {
                    "outcome": "nothing_needed",
                    "note": "",
                    "handled_at": NOW.isoformat(),
                },
            )
        reopen(self.review, ["103", "104"], NOW)
        self.assertEqual(self.review, before)

    def test_a_later_reply_to_the_same_workout_is_open(self):
        self.close("101", "103")
        self.review["sessions"]["a"]["feedback"].append(reply("106", "sore now"))
        self.assertEqual(self.open_ids(), ["106", "104", "102"])

    def test_a_note_is_listed_once_its_question_has_lapsed(self):
        later = NOW + timedelta(days=2)
        listed = open_replies(self.review, {}, later)["replies"]
        self.assertEqual(listed[0]["message_id"], "105")

    def test_refusals_change_nothing(self):
        self.close("101")
        before = copy.deepcopy(self.review)
        for ids, outcome, note, reason in (
            (["103", "999"], "nothing_needed", None, "reply_unknown"),
            (["105"], "nothing_needed", None, "reply_unknown"),
            (["103", "101"], "nothing_needed", None, "reply_already_closed"),
            (["103"], "plan_changed", " ", "reply_note_required"),
            (["103", "102"], "nothing_needed", None, "reply_note_required"),
            (["103"], "ignored", "x", "reply_outcome_invalid"),
            (["103"], "plan_changed", "x" * 501, "reply_note_too_long"),
        ):
            with self.subTest(reason), self.assertRaisesRegex(ReplyError, reason):
                self.close(*ids, outcome=outcome, note=note)
        with self.assertRaisesRegex(ReplyError, "reply_already_open"):
            reopen(self.review, ["101", "103"], NOW)
        self.assertEqual(self.review, before)

    def test_tracked_pain_needs_no_note(self):
        records = {"w": {"region": "wrist", "side": "left", "phase": "rebuild"}}
        close(self.review, records, ["102"], "nothing_needed", None, NOW)
        self.assertNotIn("102", self.open_ids())

    def test_queries_drop_old_closed_replies_and_mark_recent_ones(self):
        self.close("101", "103")
        old = compact_feedback(self.review, NOW - timedelta(days=3), NOW)
        self.assertEqual([s["id"] for s in old], ["c"])
        recent = {
            s["id"]: s
            for s in compact_feedback(self.review, NOW - timedelta(days=60), NOW)
        }
        self.assertEqual(recent["a"]["review_status"], "reviewed")
        self.assertEqual(
            recent["a"]["responses"][0]["handled"]["outcome"], "nothing_needed"
        )
        self.assertEqual(recent["c"]["review_status"], "ready_for_coach_review")
        self.review["sessions"]["a"]["review_status"] = "awaiting_next_morning_feedback"
        for days, status in ((1, "awaiting_next_morning_feedback"), (3, "reviewed")):
            now = datetime(2026, 11, 1 + days, 19, 0, tzinfo=timezone.utc)
            rows = compact_feedback(self.review, now - timedelta(days=9), now)
            self.assertEqual(
                next(r for r in rows if r["id"] == "a")["review_status"], status
            )
        self.assertEqual(recent["c"]["open_replies"], 1)


class MemoryStore:
    def __init__(self):
        self.root = {STATE_KEY: review()}
        self.saves = 0

    def load(self):
        return copy.deepcopy(self.root)

    def save_locked(self, change):
        root = copy.deepcopy(self.root)
        change(root[STATE_KEY])
        self.root, self.saves = root, self.saves + 1


class CommandTests(unittest.TestCase):
    def run_main(self, store, *argv):
        out = io.StringIO()
        with (
            mock.patch.object(cli, "Store", lambda db, athlete: store),
            mock.patch("trainer.migrate.open_database"),
            mock.patch("dotenv.load_dotenv"),
            mock.patch.dict("os.environ", {"DATABASE_URL": "synthetic"}),
            contextlib.redirect_stdout(out),
        ):
            code = cli.main(["--athlete", "alex", *argv])
        return code, out.getvalue()

    def test_list_writes_nothing_and_close_saves_once(self):
        store = MemoryStore()
        code, out = self.run_main(store, "list")
        self.assertEqual((code, store.saves), (0, 0))
        self.assertIn("warm-up timer", out)
        code, _ = self.run_main(
            store, "close", "101", "103", "--outcome", "nothing_needed"
        )
        self.assertEqual((code, store.saves), (0, 1))

    def test_a_refused_close_saves_nothing_and_says_why(self):
        store = MemoryStore()
        code, out = self.run_main(store, "close", "102", "--outcome", "nothing_needed")
        self.assertEqual((code, store.saves), (1, 0))
        self.assertIn("reply_note_required", out)
        self.assertNotIn("wrist", out)


if __name__ == "__main__":
    unittest.main()
