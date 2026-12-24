"""workouts that arrive together get one catch-up check-in."""

from datetime import datetime, timedelta, timezone
import unittest

from trainer.post_workout_review import (
    STATE_KEY,
    combine_catch_up,
    consume_replies,
    deliver,
    discover,
    in_alerted_gap,
    new_state,
    upload_gap_alerted,
)
from tests.test_feedback_routing import plain, snowflake
from tests.test_post_workout_review import (
    FakeAPI,
    MemoryStore,
    approval,
    prompts,
    workout,
)

UTC = timezone.utc
NOW = datetime(2026, 10, 28, 1, 30, tzinfo=UTC)  # Tuesday Oct 27, 18:30 Pacific
ZONE = "America/Los_Angeles"


def run(days_ago, minutes=30, external=None):
    return workout(
        start=NOW - timedelta(days=days_ago, hours=2),
        minutes=minutes,
        external=external or f"run-{days_ago}",
    )


def lift(days_ago, minutes=50, external=None):
    return workout(
        "hevy",
        "strength",
        start=NOW - timedelta(days=days_ago, hours=3),
        minutes=minutes,
        external=external or f"lift-{days_ago}",
    )


class CatchUpTests(unittest.TestCase):
    def setUp(self):
        self.state = new_state(NOW - timedelta(days=10), "alex", "channel", "1")
        self.a = approval()

    def arrive(self, rows, now=NOW, gaps=()):
        discover(self.state, rows, self.a, now)
        prompts(self.state, rows, self.a, now)
        return combine_catch_up(self.state, now, gaps)

    def send(self, now=NOW):
        api = FakeAPI()
        deliver(self.state, api, MemoryStore(self.state), now, ZONE)
        return api

    def catch_up(self):
        return next(
            e for k, e in self.state["outbox"].items() if k.startswith("catchup:")
        )

    # The Nov 24 and Nov 26 runs arrived in one upload after a 3.5-day gap.
    def test_two_late_runs_become_one_message(self):
        key = self.arrive([run(3), run(1)])
        api = self.send()
        self.assertEqual(len(api.sent), 1)
        text = api.sent[0]["content"]
        self.assertIn("- Mon Oct 26 run, 30 min\n- Sat Oct 24 run, 30 min", text)
        self.assertIn("How hard did Monday's run (Oct 26) feel (effort 0–10)?", text)
        self.assertIn("Did your right ankle bother you", text)
        self.assertNotIn("knee", text)
        self.assertIn("anything else happen", text)
        posts = [e for k, e in self.state["outbox"].items() if k.startswith("post:")]
        self.assertEqual({e["status"] for e in posts}, {"combined"})
        self.assertEqual({e["combined_into"] for e in posts}, {key})
        self.assertEqual(self.state["outbox"][key]["status"], "sent")

    def test_run_and_lift_together_ask_each_joint_once(self):
        self.arrive(
            [run(0, external="r"), lift(0, external="l")], now=NOW + timedelta(hours=1)
        )
        text = self.catch_up()["content"]
        # Only the tracked ankle the run loaded; the lift loaded nothing tracked.
        self.assertIn("Did your right ankle bother you", text)
        self.assertNotIn("knee", text)
        self.assertNotIn("shoulder", text)

    def test_six_workouts_list_four_and_count_the_rest(self):
        self.arrive([run(d) for d in range(1, 7)])
        text = self.catch_up()["content"]
        self.assertEqual(text.count("\n- "), 5)
        self.assertIn("- and 2 more", text)
        self.assertEqual(len(self.catch_up()["covers"]), 6)

    def test_single_workout_is_unchanged(self):
        self.assertIsNone(self.arrive([run(0)]))
        ((key, event),) = self.state["outbox"].items()
        self.assertTrue(key.startswith("post:"))
        self.assertIn("came through", event["content"])

    def alert_root(self, last_success, healthy_since=None, delivery="sent"):
        incident = {
            "source": "healthkit",
            "delivery": delivery,
            "last_success": last_success.isoformat(),
        }
        if healthy_since:
            incident["healthy_since"] = healthy_since.isoformat()
        return {"sync_alerts_v1": {"incidents": {"healthkit": incident}, "history": []}}

    def test_sync_alert_gap_is_mentioned(self):
        gaps = upload_gap_alerted(
            self.alert_root(NOW - timedelta(days=4), NOW - timedelta(minutes=5))
        )
        self.arrive([run(3), run(1)], gaps=gaps)
        self.assertTrue(
            self.catch_up()["content"].startswith(
                "Your phone hadn't synced for a few days"
            )
        )

    def test_short_alerted_gap_is_not_called_a_few_days(self):
        gaps = upload_gap_alerted(self.alert_root(NOW - timedelta(hours=40)))
        self.arrive([run(1), run(0)], gaps=gaps)
        self.assertTrue(
            self.catch_up()["content"].startswith(
                "These workouts came through together"
            )
        )

    def test_alert_for_a_later_gap_is_not_mentioned(self):
        self.arrive(
            [run(3), run(1)],
            gaps=upload_gap_alerted(self.alert_root(NOW - timedelta(days=2))),
        )
        self.assertTrue(
            self.catch_up()["content"].startswith(
                "These workouts came through together"
            )
        )

    # Review finding: the Nov 24 alert stays in state, and must not label next week's catch-ups.
    def test_old_recovered_alert_is_not_mentioned(self):
        gaps = upload_gap_alerted(
            self.alert_root(NOW - timedelta(days=9), NOW - timedelta(days=6))
        )
        self.arrive([run(3), run(1)], gaps=gaps)
        self.assertTrue(
            self.catch_up()["content"].startswith(
                "These workouts came through together"
            )
        )

    def test_upload_gap_reads_sent_healthkit_alerts_only(self):
        self.assertEqual(
            upload_gap_alerted(self.alert_root(NOW, delivery="pending")), []
        )
        self.assertEqual(upload_gap_alerted({}), [])
        root = self.alert_root(NOW - timedelta(days=4))
        root["sync_alerts_v1"]["history"] = [
            {
                "source": "healthkit",
                "delivery": "sent",
                "last_success": "2026-10-01T00:00:00+00:00",
                "healthy_since": "2026-10-03T00:00:00+00:00",
            }
        ]
        gaps = upload_gap_alerted(root)
        self.assertTrue(in_alerted_gap(gaps, datetime(2026, 10, 2, tzinfo=UTC)))
        self.assertFalse(in_alerted_gap(gaps, datetime(2026, 10, 10, tzinfo=UTC)))

    def test_stale_post_is_expired_not_combined(self):
        self.arrive([run(3)], now=NOW - timedelta(days=2, hours=1))
        stale = next(iter(self.state["outbox"]))
        self.assertIsNone(self.arrive([run(3), run(0)]))
        self.assertEqual(self.state["outbox"][stale]["status"], "expired")

    def test_heads_up_is_carried_into_the_catch_up(self):
        rows = [run(3), run(1)]
        discover(self.state, rows, self.a, NOW)
        prompts(self.state, rows, self.a, NOW)
        newest = max(self.state["sessions"].values(), key=lambda s: s["end_time"])
        newest["intensity_check"] = {
            "verdict": "harder_than_prescribed",
            "heads_up": "Heads-up: avg HR was high.",
        }
        combine_catch_up(self.state, NOW)
        self.assertIn(
            "For Monday's run (Oct 26): Heads-up: avg HR was high.",
            self.catch_up()["content"],
        )

    def test_unsent_catch_up_absorbs_a_later_arrival(self):
        first = self.arrive([run(3), run(2)])
        second = self.arrive([run(3), run(2), run(1)], now=NOW + timedelta(minutes=30))
        self.assertNotEqual(first, second)
        self.assertEqual(self.state["outbox"][first]["status"], "combined")
        self.assertEqual(len(self.state["outbox"][second]["covers"]), 3)
        self.assertEqual(len(self.send(NOW + timedelta(minutes=30)).sent), 1)

    def test_sent_post_is_not_pulled_into_a_catch_up(self):
        self.arrive([run(2)])
        self.send()
        self.assertIsNone(
            self.arrive([run(2), run(1)], now=NOW + timedelta(minutes=30))
        )

    # --- replies ---------------------------------------------------------
    def sent_catch_up(self):
        self.arrive([run(3), run(1)])
        self.send()
        event = self.catch_up()
        event["message_id"] = snowflake(NOW)
        return event, [self.state["sessions"][s] for s in event["covers"]]

    def test_reply_is_saved_on_every_workout(self):
        event, sessions = self.sent_catch_up()
        reply = plain(
            10,
            "Effort 5. Knee a bit sore Saturday, fine today",
            parent=event["message_id"],
        )
        consume_replies(self.state, [reply], NOW + timedelta(minutes=15))
        newest, older = sessions
        self.assertEqual([len(s["feedback"]) for s in sessions], [1, 1])
        self.assertEqual(newest["feedback"][0]["effort_0_10"], 5)
        self.assertIsNone(older["feedback"][0]["effort_0_10"])
        self.assertEqual(older["feedback"][0]["text"], reply["content"])
        self.assertEqual(older["feedback"][0]["catch_up"], event["covers"])
        self.assertEqual(
            {s["review_status"] for s in sessions}, {"ready_for_coach_review"}
        )
        ack = self.state["outbox"]["ack:" + reply["id"]]
        self.assertTrue(
            ack["content"].startswith("Saved your feedback for the 2 workouts")
        )
        self.assertIn("Effort recorded as 5/10 for Monday's run", ack["content"])

    def test_reply_naming_a_day_saves_that_days_effort(self):
        event, (newest, older) = self.sent_catch_up()
        consume_replies(
            self.state,
            [
                plain(
                    10, "Saturday effort 7, Monday effort 4", parent=event["message_id"]
                )
            ],
            NOW + timedelta(minutes=15),
        )
        self.assertEqual(
            (newest["feedback"][0]["effort_0_10"], older["feedback"][0]["effort_0_10"]),
            (4, 7),
        )

    def test_comma_clause_keeps_the_day_named_before_it(self):
        event, (newest, older) = self.sent_catch_up()
        consume_replies(
            self.state,
            [
                plain(
                    10,
                    "Saturday felt rough, effort 8. Monday was easy",
                    parent=event["message_id"],
                )
            ],
            NOW + timedelta(minutes=15),
        )
        self.assertEqual(
            (newest["feedback"][0]["effort_0_10"], older["feedback"][0]["effort_0_10"]),
            (None, 8),
        )

    def test_ack_lists_at_most_four_workouts(self):
        self.arrive([run(d) for d in range(1, 7)])
        self.send()
        event = self.catch_up()
        event["message_id"] = snowflake(NOW)
        msg = plain(10, "All fine, effort 3", parent=event["message_id"])
        consume_replies(self.state, [msg], NOW + timedelta(minutes=15))
        ack = self.state["outbox"]["ack:" + msg["id"]]["content"]
        self.assertIn("; and 2 more)", ack)

    def test_unlabelled_number_is_not_saved_as_effort(self):
        event, (newest, older) = self.sent_catch_up()
        msg = plain(10, "Saturday was a 7", parent=event["message_id"])
        consume_replies(self.state, [msg], NOW + timedelta(minutes=15))
        self.assertIsNone(older["feedback"][0]["effort_0_10"])
        self.assertIn(
            "What was your overall effort, from 0–10?",
            self.state["outbox"]["ack:" + msg["id"]]["content"],
        )

    def test_plain_message_goes_to_the_catch_up_without_a_question(self):
        event, sessions = self.sent_catch_up()
        before = set(self.state["outbox"])
        consume_replies(
            self.state,
            [plain(10, "Both felt fine, effort 3")],
            NOW + timedelta(minutes=15),
        )
        self.assertEqual(
            [s["feedback"][0]["routing"] for s in sessions], ["single_pending"] * 2
        )
        new = [k for k in self.state["outbox"] if k not in before]
        self.assertEqual([k.split(":")[0] for k in new], ["ack"])
        self.assertTrue(
            self.state["outbox"][new[0]]["content"].startswith(
                "Saved that to your 2 catch-up workouts."
            )
        )

    def test_clarify_question_shows_the_catch_up_covers_more_than_one(self):
        event, sessions = self.sent_catch_up()
        discover(self.state, [lift(0, external="l")], self.a, NOW)
        prompts(self.state, [lift(0, external="l")], self.a, NOW)
        post = next(
            e
            for k, e in self.state["outbox"].items()
            if k.startswith("post:") and e["status"] == "pending"
        )
        post.update(
            status="sent",
            message_id=snowflake(NOW + timedelta(minutes=1)),
            sent_at=(NOW + timedelta(minutes=1)).isoformat(),
        )
        consume_replies(
            self.state, [plain(10, "Felt fine")], NOW + timedelta(minutes=15)
        )
        question = next(
            e for k, e in self.state["outbox"].items() if k.startswith("clarify:")
        )
        self.assertIn(
            "Monday Oct 26 run and 1 earlier workout (catch-up)", question["content"]
        )

    def test_wrong_undoes_the_answer_on_every_workout(self):
        event, sessions = self.sent_catch_up()
        consume_replies(
            self.state,
            [plain(10, "Both felt fine, effort 3")],
            NOW + timedelta(minutes=15),
        )
        consume_replies(self.state, [plain(12, "wrong")], NOW + timedelta(minutes=20))
        self.assertEqual([s["feedback"] for s in sessions], [[], []])
        self.assertEqual(
            {s["review_status"] for s in sessions}, {"awaiting_post_workout_feedback"}
        )

    def test_on_time_run_in_a_catch_up_still_gets_its_morning_check(self):
        self.arrive(
            [run(0, external="r"), lift(0, external="l")], now=NOW + timedelta(hours=1)
        )
        self.send(NOW + timedelta(hours=1))
        self.catch_up()["sent_at"] = (NOW + timedelta(hours=1)).isoformat()
        morning = NOW + timedelta(hours=13)  # Wednesday 06:30 Pacific
        prompts(self.state, [], self.a, morning)
        self.assertTrue(any(k.startswith("morning:") for k in self.state["outbox"]))

    def test_tick_combines_end_to_end(self):
        from trainer.post_workout_review import tick

        store = MemoryStore(self.state, [run(3), run(1)])
        api = FakeAPI()
        result = tick(store, api, NOW)
        self.assertEqual(result["sent"], 1)
        saved = store.load()[STATE_KEY]
        self.assertEqual(sum(k.startswith("catchup:") for k in saved["outbox"]), 1)


if __name__ == "__main__":
    unittest.main()
