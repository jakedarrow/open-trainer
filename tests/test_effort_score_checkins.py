"""check-ins use Apple's effort score instead of asking for effort."""

from datetime import timedelta
from decimal import Decimal
import unittest

from trainer.feedback_routing import EFFORT_QUESTION
from trainer.post_workout_review import (
    combine_catch_up,
    consume_replies,
    discover,
    new_state,
    tick,
)
from tests.test_catch_up_checkin import lift, run
from tests.test_post_workout_review import (
    NOW,
    FakeAPI,
    MemoryStore,
    approval,
    prompts,
    workout,
)
from trainer.trainer_core import workout_effort
from trainer.trainer_metrics import compact_feedback


def scored(row, estimate="6.0", rating=None):
    return {
        **row,
        "effort_score_estimated": Decimal(estimate) if estimate else None,
        "effort_score_user": Decimal(rating) if rating else None,
    }


def reply(text, parent, mid="20"):
    return {
        "id": mid,
        "author": {"id": "alex"},
        "content": text,
        "message_reference": {"message_id": parent},
    }


class SingleCheckInTests(unittest.TestCase):
    def setUp(self):
        self.state = new_state(NOW - timedelta(days=10), "alex", "channel", "1")
        self.a = approval()

    def build(self, rows, now=NOW):
        discover(self.state, rows, self.a, now)
        prompts(self.state, rows, self.a, now)
        return list(self.state["sessions"].values())

    def post(self, session):
        return self.state["outbox"]["post:" + session["id"]]

    def sent(self, session, mid="10"):
        self.post(session).update(
            status="sent", message_id=mid, sent_at=NOW.isoformat()
        )

    def ack(self, mid="20"):
        return self.state["outbox"]["ack:" + mid]

    def test_run_with_apple_score_states_it_and_asks_only_joints_and_symptoms(self):
        (s,) = self.build([scored(workout())])
        text = self.post(s)["content"]
        self.assertIn("Apple rated this run 6/10.", text)
        self.assertNotIn("effort 0–10", text)
        self.assertNotIn("How hard", text)
        self.assertNotIn("effort", text.split("\n\n")[1])
        self.assertIn("right ankle is in its rebuild phase", text)
        self.assertIn("How did it feel during and after (pain 0–10)?", text)
        self.assertIn("Any other soreness or symptoms, or anything else", text)
        self.assertEqual(
            workout_effort(s),
            {
                "value": 6.0,
                "source": "apple_estimate",
                "watch_rating": None,
                "apple_estimate": 6.0,
                "athlete_reply": None,
            },
        )

    def test_scored_run_with_no_tracked_joint_still_asks_symptoms(self):
        rows = [scored(workout())]
        discover(self.state, rows, self.a, NOW)
        prompts(self.state, rows, self.a, NOW, [])
        (s,) = self.state["sessions"].values()
        text = self.post(s)["content"]
        self.assertIn("Apple rated this run 6/10.", text)
        self.assertIn("Any soreness or symptoms, or anything else worth noting?", text)
        self.assertNotIn("effort", text)

    def test_athletes_watch_rating_is_used_and_labelled(self):
        (s,) = self.build([scored(workout(), "6.0", "7.0")])
        self.assertIn(
            "You rated this run 7/10 on your Watch; Apple estimated 6.",
            self.post(s)["content"],
        )
        effort = workout_effort(s)
        self.assertEqual((effort["value"], effort["source"]), (7.0, "watch_rating"))
        self.assertEqual(effort["apple_estimate"], 6.0)

    def test_run_without_score_is_asked_as_now(self):
        (s,) = self.build([workout()])
        text = self.post(s)["content"]
        self.assertIn("How hard did it feel (effort 0–10)?", text)
        self.assertIn("Label pain separately from effort.", text)
        self.assertNotIn("Apple rated", text)
        self.assertIsNone(workout_effort(s))
        self.assertNotIn("effort_scores", s)

    def test_reply_without_effort_records_apples_score_and_never_asks(self):
        (s,) = self.build([scored(workout())])
        self.sent(s)
        consume_replies(self.state, [reply("ankle 1/10, felt fine", "10")], NOW)
        text = self.ack()["content"]
        self.assertIn(
            "Apple rated this run 6/10. I've recorded that as its effort.", text
        )
        self.assertNotIn(EFFORT_QUESTION.strip(), text)
        self.assertNotIn("effort_followup_for", self.ack())
        self.assertEqual(workout_effort(s)["source"], "apple_estimate")

    def test_athletes_reply_is_kept_beside_apples_score_not_over_it(self):
        (s,) = self.build([scored(workout())])
        self.sent(s)
        consume_replies(self.state, [reply("effort 4, ankle fine", "10")], NOW)
        self.assertEqual(s["feedback"][0]["effort_0_10"], 4)
        self.assertEqual(s["effort_scores"], {"apple_estimate": 6.0})
        effort = workout_effort(s)
        self.assertEqual((effort["value"], effort["source"]), (6.0, "apple_estimate"))
        self.assertEqual(effort["athlete_reply"], 4)
        self.assertIn("Effort recorded as 4/10.", self.ack()["content"])
        self.assertIn("Both are kept.", self.ack()["content"])

    def test_unscored_run_reply_without_effort_still_gets_the_followup(self):
        (s,) = self.build([workout()])
        self.sent(s)
        consume_replies(self.state, [reply("ankle fine", "10")], NOW)
        self.assertIn(EFFORT_QUESTION, self.ack()["content"])
        self.assertEqual(self.ack()["effort_followup_for"], s["id"])
        self.assertEqual(workout_effort(s), None)

    def test_feedback_query_shows_effort_with_its_source(self):
        (s,) = self.build([scored(workout())])
        self.sent(s)
        consume_replies(self.state, [reply("effort 4", "10")], NOW)
        (item,) = compact_feedback(
            self.state, NOW - timedelta(days=1), NOW + timedelta(hours=1)
        )
        self.assertEqual(item["effort"]["source"], "apple_estimate")
        self.assertEqual(item["effort"]["athlete_reply"], 4)


class ScoreTimingTests(SingleCheckInTests):
    """Apple's score can reach Neon a few minutes after the run itself."""

    def test_just_finished_run_waits_briefly_for_its_score(self):
        row = workout(start=NOW - timedelta(minutes=25))  # ended 5 minutes ago
        (s,) = self.build([row])
        self.assertNotIn("post:" + s["id"], self.state["outbox"])
        self.build([scored(row)], NOW + timedelta(minutes=5))
        self.assertIn("Apple rated this run 6/10.", self.post(s)["content"])

    def test_run_still_unscored_after_the_wait_is_asked_as_now(self):
        row = workout(start=NOW - timedelta(minutes=25))
        self.build([row])
        (s,) = self.build([row], NOW + timedelta(minutes=11))
        self.assertIn("effort 0–10", self.post(s)["content"])

    def test_queued_checkin_is_rewritten_when_score_arrives_before_sending(self):
        row = workout()
        (s,) = self.build([row])
        self.assertIn("effort 0–10", self.post(s)["content"])
        self.assertEqual(self.post(s)["status"], "pending")  # e.g. held by quiet hours
        self.build([scored(row)], NOW + timedelta(hours=1))
        text = self.post(s)["content"]
        self.assertIn("Apple rated this run 6/10.", text)
        self.assertNotIn("effort 0–10", text)
        self.assertTrue(self.post(s)["effort_scored"])

    def test_rewrite_keeps_the_run_intensity_heads_up(self):
        row = workout()
        (s,) = self.build([row])
        s["intensity_check"] = {"heads_up": "Avg HR was high."}
        self.post(s)["intensity_checked"] = True
        self.build([scored(row)], NOW + timedelta(hours=1))
        head = self.post(s)["content"].split("\n\n")[0]
        self.assertIn("Apple rated this run 6/10.", head)
        self.assertTrue(head.endswith("Avg HR was high."))

    def test_sent_checkin_is_never_rewritten(self):
        row = workout()
        (s,) = self.build([row])
        self.sent(s)
        before = self.post(s)["content"]
        self.build([scored(row)], NOW + timedelta(hours=1))
        self.assertEqual(self.post(s)["content"], before)
        self.assertEqual(s["effort_scores"], {"apple_estimate": 6.0})

    def test_later_row_without_score_never_clears_it(self):
        row = workout()
        (s,) = self.build([scored(row)])
        self.build([row], NOW + timedelta(hours=1))
        self.assertEqual(s["effort_scores"], {"apple_estimate": 6.0})

    def test_unsent_effort_followup_is_dropped_once_score_arrives(self):
        row = workout()
        (s,) = self.build([row])
        self.sent(s)
        consume_replies(self.state, [reply("ankle fine", "10")], NOW)
        self.assertIn(EFFORT_QUESTION, self.ack()["content"])
        self.build([scored(row)], NOW + timedelta(hours=1))
        self.assertNotIn(EFFORT_QUESTION.strip(), self.ack()["content"])
        self.assertIn("Your approved program is unchanged.", self.ack()["content"])

    def test_score_synced_after_checkin_was_sent_stops_the_followup(self):
        """End to end: asked for effort, then the score lands before the athlete's reply is read."""
        row = workout()
        store = MemoryStore(self.state, rows=[row], a=self.a)
        api = FakeAPI()
        tick(store, api, NOW)
        ((sent,),) = [api.sent]
        self.assertIn("effort 0–10", sent["content"])
        api.history.append(reply("ankle fine, no pain", api.history[0]["id"], "500"))
        store.rows = [scored(row)]
        tick(store, api, NOW + timedelta(hours=1))
        ack = api.sent[-1]["content"]
        self.assertIn(
            "Apple rated this run 6/10. I've recorded that as its effort.", ack
        )
        self.assertNotIn(EFFORT_QUESTION.strip(), ack)


class CatchUpTests(unittest.TestCase):
    def setUp(self):
        self.state = new_state(NOW - timedelta(days=10), "alex", "channel", "1")
        self.a = approval()

    def arrive(self, rows, now=NOW):
        discover(self.state, rows, self.a, now)
        prompts(self.state, rows, self.a, now)
        key = combine_catch_up(self.state, now)
        return self.state["outbox"][key]

    def sessions(self):
        by_day = sorted(self.state["sessions"].values(), key=lambda s: s["end_time"])
        return by_day

    def send(self, event, mid="10"):
        event.update(status="sent", message_id=mid, sent_at=NOW.isoformat())

    def test_mixed_catch_up_states_the_score_and_asks_effort_only_for_the_other(self):
        event = self.arrive([lift(2), scored(run(1))])
        text = event["content"]
        self.assertIn("- Mon Oct 26 run, 30 min (Apple rated it 6/10)", text)
        self.assertIn("- Sun Oct 25 lift, 50 min\n", text)
        self.assertIn("How hard did Sunday's lift (Oct 25) feel (effort 0–10)?", text)
        self.assertNotIn("Monday's run (Oct 26) feel", text)
        self.assertIn("Did your right ankle bother you", text)
        older_lift, newest_run = self.sessions()
        self.assertEqual(event["effort_asked_for"], older_lift["id"])
        self.assertEqual(event["session_id"], newest_run["id"])

    def test_mixed_catch_up_unlabelled_effort_goes_to_the_unscored_workout(self):
        event = self.arrive([lift(2), scored(run(1))])
        self.send(event)
        consume_replies(self.state, [reply("effort 5, ankle fine", "10")], NOW)
        older_lift, newest_run = self.sessions()
        self.assertEqual(older_lift["feedback"][0]["effort_0_10"], 5)
        self.assertIsNone(newest_run["feedback"][0]["effort_0_10"])
        self.assertEqual(workout_effort(newest_run)["source"], "apple_estimate")
        self.assertEqual(workout_effort(older_lift)["source"], "athlete_reply")
        self.assertNotIn(
            EFFORT_QUESTION.strip(), self.state["outbox"]["ack:20"]["content"]
        )

    def test_mixed_catch_up_followup_asks_only_the_unscored_workout(self):
        event = self.arrive([lift(2), scored(run(1))])
        self.send(event)
        consume_replies(self.state, [reply("ankle fine", "10")], NOW)
        older_lift, _ = self.sessions()
        ack = self.state["outbox"]["ack:20"]
        self.assertIn("For Sunday's lift (Oct 25):" + EFFORT_QUESTION, ack["content"])
        self.assertEqual(ack["session_id"], older_lift["id"])
        # A bare "6" answering that follow-up lands on the lift.
        ack.update(status="sent", message_id="30", sent_at=NOW.isoformat())
        consume_replies(
            self.state, [reply("6", "30", "40")], NOW + timedelta(minutes=5)
        )
        self.assertEqual(older_lift["feedback"][-1]["effort_0_10"], 6)

    def test_all_scored_catch_up_asks_no_effort_and_sends_no_followup(self):
        event = self.arrive([scored(run(2), "4.0"), scored(run(1))])
        text = event["content"]
        self.assertIn("(Apple rated it 6/10)", text)
        self.assertIn("(Apple rated it 4/10)", text)
        self.assertNotIn("effort", text)
        self.assertIn("Any other soreness or symptoms?", text)
        self.assertIn("Did your right ankle bother you", text)
        self.assertIsNone(event["effort_asked_for"])
        self.send(event)
        consume_replies(self.state, [reply("ankle fine", "10")], NOW)
        self.assertNotIn(
            EFFORT_QUESTION.strip(), self.state["outbox"]["ack:20"]["content"]
        )

    def test_unsent_catch_up_shows_a_score_that_synced_since(self):
        older, newer = run(2), run(1)
        event = self.arrive([older, newer])
        self.assertIn("How hard did Monday's run (Oct 26) feel", event["content"])
        event = self.arrive([older, scored(newer)], NOW + timedelta(hours=1))
        self.assertIn("(Apple rated it 6/10)", event["content"])
        self.assertIn("How hard did Sunday's run (Oct 25) feel", event["content"])

    def test_listed_unscored_workout_is_asked_not_a_hidden_one(self):
        rows = [scored(run(d, external=f"r{d}")) for d in range(1, 5)] + [lift(5)]
        event = self.arrive(rows)
        self.assertIn("- and 1 more", event["content"])
        self.assertNotIn("effort 0–10", event["content"])
        self.assertIsNone(event["effort_asked_for"])


class SourceTests(unittest.TestCase):
    def test_score_on_an_apple_lift_merged_into_hevy_is_recorded(self):
        state = new_state(NOW - timedelta(days=10), "alex", "channel", "1")
        hevy = lift(0, external="h")
        apple = scored(
            workout(
                category="Traditional Strength Training",
                start=hevy["start_time"],
                minutes=50,
                external="a",
            )
        )
        discover(state, [hevy], approval(), NOW)
        discover(state, [hevy, apple], approval(), NOW)
        (s,) = state["sessions"].values()
        self.assertEqual(s["effort_scores"], {"apple_estimate": 6.0})
        self.assertIn("apple_health:a", s["aliases"])

    def test_review_store_selects_both_score_columns(self):
        from unittest.mock import MagicMock

        from trainer.post_workout_review import ReviewStore

        db = MagicMock()
        cursor = db.get_cursor.return_value.__enter__.return_value
        cursor.fetchall.return_value = []
        ReviewStore(db, "alex").workouts(NOW)
        sql = cursor.execute.call_args[0][0]
        self.assertIn("effort_score_estimated", sql)
        self.assertIn("effort_score_user", sql)


if __name__ == "__main__":
    unittest.main()
