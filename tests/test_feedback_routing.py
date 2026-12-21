import copy
from datetime import datetime, timedelta, timezone
import unittest

from trainer.feedback_routing import (
    DISCORD_EPOCH_MS,
    backfill_candidates,
    pending_checkins,
    routing,
)
from trainer.post_workout_review import (
    STATE_KEY,
    consume_replies,
    deliver,
    discover,
    new_state,
    tick,
)
from trainer.commands.import_unthreaded_feedback import run as backfill_run
from tests.test_post_workout_review import (
    FakeAPI,
    MemoryStore,
    approval,
    prompts,
    workout,
)

UTC = timezone.utc
NOW = datetime(
    2026, 10, 28, 1, 30, tzinfo=UTC
)  # Tuesday 18:30 Pacific (outside quiet hours)


def snowflake(moment):
    return str((int(moment.timestamp() * 1000) - DISCORD_EPOCH_MS) << 22)


def plain(minutes, text, author="alex", parent=None):
    at = NOW + timedelta(minutes=minutes)
    msg = {
        "id": snowflake(at),
        "timestamp": at.isoformat(),
        "author": {"id": author},
        "content": text,
        "type": 0,
    }
    if parent:
        msg.update(type=19, message_reference={"message_id": parent})
    return msg


class Fixture:
    def setUp(self):
        self.state = new_state(NOW - timedelta(hours=6), "alex", "channel", "1")
        self.a = approval()

    def add_session(self, row, sent_at=NOW):
        discover(self.state, [row], self.a, NOW)
        prompts(self.state, [row], self.a, NOW)
        sid = next(
            s
            for s, v in self.state["sessions"].items()
            if row["source"] + ":" + row["external_id"] in v["aliases"]
        )
        event = self.state["outbox"]["post:" + sid]
        event.update(
            status="sent", message_id=snowflake(sent_at), sent_at=sent_at.isoformat()
        )
        return self.state["sessions"][sid]

    def run_session(self, **kw):
        return self.add_session(workout(), **kw)

    def lift_session(self):
        return self.add_session(
            workout(
                "hevy",
                "strength",
                start=NOW - timedelta(hours=3),
                minutes=60,
                external="lift1",
            ),
            sent_at=NOW - timedelta(minutes=5),
        )

    def new_outbox(self, before):
        return {k: v for k, v in self.state["outbox"].items() if k not in before}


class RoutingTests(Fixture, unittest.TestCase):
    # --- single pending -------------------------------------------------
    def test_single_pending_plain_message_is_saved_and_acknowledged(self):
        s = self.run_session()
        before = set(self.state["outbox"])
        consume_replies(
            self.state,
            [plain(10, "Felt amazing, effort 3, ankle and knee fine")],
            NOW + timedelta(minutes=15),
        )
        self.assertEqual(len(s["feedback"]), 1)
        f = s["feedback"][0]
        self.assertEqual(
            (f["phase"], f["effort_0_10"], f["routing"]), ("post", 3, "single_pending")
        )
        self.assertEqual(s["review_status"], "awaiting_next_morning_feedback")
        ((key, ack),) = self.new_outbox(before).items()
        self.assertTrue(
            ack["content"].startswith("Saved that to Tuesday's run (Oct 27).")
        )
        self.assertIn("Reply 'wrong' to undo.", ack["content"])
        self.assertIn("Effort recorded as 3/10", ack["content"])
        self.assertFalse(ack["proactive"])

    def test_consecutive_lines_share_one_ack_and_follow_ups_continue(self):
        s = self.run_session()
        before = set(self.state["outbox"])
        consume_replies(
            self.state,
            [plain(10, "Felt amazing"), plain(11, "Effort 4")],
            NOW + timedelta(minutes=15),
        )
        self.assertEqual(len(s["feedback"]), 2)
        acks = self.new_outbox(before)
        self.assertEqual(len(acks), 1)
        content = next(iter(acks.values()))["content"]
        self.assertIn("Saved your 2 messages", content)
        self.assertNotIn("What was your overall effort", content)
        # A later run of the worker still treats a line 20 minutes later as a continuation...
        consume_replies(
            self.state,
            [plain(30, "Left knee was fine too")],
            NOW + timedelta(minutes=35),
        )
        self.assertEqual(len(s["feedback"]), 3)
        # ...but not general chat hours later.
        consume_replies(
            self.state,
            [plain(300, "Can we talk about my schedule?")],
            NOW + timedelta(hours=6),
        )
        self.assertEqual(len(s["feedback"]), 3)

    def test_morning_checkin_receives_plain_message(self):
        s = self.run_session()
        consume_replies(
            self.state, [plain(10, "Effort 3")], NOW + timedelta(minutes=15)
        )
        morning = NOW + timedelta(hours=11)  # 05:30 Pacific
        prompts(self.state, [], self.a, morning)
        event = self.state["outbox"]["morning:" + s["id"]]
        event.update(
            status="sent", message_id=snowflake(morning), sent_at=morning.isoformat()
        )
        consume_replies(
            self.state,
            [plain(11 * 60 + 20, "Ankle and knee both fine walking around")],
            morning + timedelta(minutes=30),
        )
        self.assertEqual(s["feedback"][-1]["phase"], "morning")
        self.assertEqual(s["review_status"], "ready_for_coach_review")

    def test_bare_number_after_effort_followup_is_effort(self):
        s = self.run_session()
        consume_replies(
            self.state, [plain(10, "Felt amazing")], NOW + timedelta(minutes=15)
        )
        ack = self.state["outbox"][routing(self.state)["auto"][-1]["ack_key"]]
        self.assertIn("What was your overall effort", ack["content"])
        sent = NOW + timedelta(hours=2)
        ack.update(status="sent", message_id=snowflake(sent), sent_at=sent.isoformat())
        consume_replies(self.state, [plain(150, "4")], NOW + timedelta(hours=3))
        self.assertEqual(s["feedback"][-1]["effort_0_10"], 4)
        # The follow-up closes once answered; it doesn't keep the session open for chat.
        consume_replies(
            self.state, [plain(300, "random chat")], NOW + timedelta(hours=6)
        )
        self.assertEqual(len(s["feedback"]), 2)

    def test_explicit_reply_path_is_unchanged(self):
        s = self.run_session()
        event = self.state["outbox"]["post:" + s["id"]]
        consume_replies(
            self.state,
            [plain(10, "Effort 3", parent=event["message_id"])],
            NOW + timedelta(minutes=15),
        )
        self.assertEqual(len(s["feedback"]), 1)
        self.assertNotIn("routing", s["feedback"][0])
        self.assertFalse(routing(self.state)["auto"])

    def test_bodyweight_number_is_not_workout_feedback(self):
        s = self.run_session()
        for i, text in enumerate(("182.4 lb", "185", "185.4", "84 kg", "185 lbs")):
            consume_replies(
                self.state, [plain(10 + i, text)], NOW + timedelta(minutes=15)
            )
        self.assertFalse(s["feedback"])
        self.assertFalse(routing(self.state)["auto"])

    def test_weigh_in_spellings_bodyweight_records_are_not_workout_feedback(self):
        # routing skips exactly what bodyweight.py records as a weigh-in, so
        # these no longer double up as check-in answers.
        s = self.run_session()
        for i, text in enumerate(
            ("185.", "185!", "185 lb.", "185#", "185 kgs", "84 kilos", "38 kg")
        ):
            consume_replies(
                self.state, [plain(10 + i, text)], NOW + timedelta(minutes=15)
            )
        self.assertFalse(s["feedback"])
        self.assertFalse(routing(self.state)["auto"])

    def test_weigh_ins_in_own_words_are_not_workout_feedback(self):
        # real weigh-ins from the audit were filed to the open check-in.
        s = self.run_session()
        texts = (
            "Weighed in at 198.1lbs this morning",
            "195.5 this morning!",
            "194.3lbs this morning!",
            "196.1lbs today!",
            "197 pounds this morning!",
        )
        for i, text in enumerate(texts):
            consume_replies(
                self.state, [plain(10 + i, text)], NOW + timedelta(minutes=15)
            )
        self.assertFalse(s["feedback"])
        self.assertFalse(routing(self.state)["auto"])
        self.assertFalse(routing(self.state)["questions"])

    def test_weigh_in_replying_to_a_checkin_is_not_workout_feedback(self):
        s = self.run_session()
        msg = plain(10, "196.1lbs today!", parent=snowflake(NOW))  # the check-in
        consume_replies(self.state, [msg], NOW + timedelta(minutes=15))
        self.assertFalse(s["feedback"])
        self.assertNotIn("ack:" + msg["id"], self.state["outbox"])  # no "Saved..."

    def test_mixed_weight_and_workout_message_keeps_the_workout_part(self):
        # bodyweight.py asks the athlete to send the weight alone; the whole message
        # is still saved to the open check-in, unchanged.
        s = self.run_session()
        consume_replies(
            self.state,
            [plain(10, "196 and the run felt great")],
            NOW + timedelta(minutes=15),
        )
        self.assertEqual(
            [f["text"] for f in s["feedback"]], ["196 and the run felt great"]
        )
        self.assertIsNone(s["feedback"][0]["effort_0_10"])

    def test_effort_and_pain_numbers_still_reach_the_open_checkin(self):
        for text in ("5/10", "pain 1 out of 10 this morning", "effort 5/10 today"):
            with self.subTest(text=text):
                self.setUp()
                s = self.run_session()
                consume_replies(
                    self.state, [plain(10, text)], NOW + timedelta(minutes=15)
                )
                self.assertEqual([f["text"] for f in s["feedback"]], [text])

    def test_numbers_that_are_not_a_weight_reach_the_open_checkin(self):
        # these were dropped as "bodyweight" before, but bodyweight.py never
        # records them (outside its lb/kg ranges), so they belonged nowhere.
        for text in ("45", "60", "75", "500", "182.456", "250 kg"):
            with self.subTest(text=text):
                self.setUp()
                s = self.run_session()
                consume_replies(
                    self.state, [plain(10, text)], NOW + timedelta(minutes=15)
                )
                self.assertEqual([f["text"] for f in s["feedback"]], [text])

    def test_reply_to_weigh_in_prompt_is_not_workout_feedback(self):
        s = self.run_session()
        self.lift_session()
        weigh_in = snowflake(
            NOW + timedelta(minutes=1)
        )  # a message outside this outbox
        consume_replies(
            self.state,
            [plain(10, "Felt heavy today", parent=weigh_in)],
            NOW + timedelta(minutes=15),
        )
        consume_replies(
            self.state, [plain(11, "Felt amazing")], NOW + timedelta(minutes=15)
        )  # opens a question
        consume_replies(
            self.state,
            [plain(12, "186 and bloated", parent=weigh_in)],
            NOW + timedelta(minutes=15),
        )
        held = routing(self.state)["unassigned"]
        self.assertEqual([v["text"] for v in held.values()], ["Felt amazing"])
        self.assertFalse(s["feedback"])

    def test_other_users_and_bots_are_ignored(self):
        s = self.run_session()
        bot = plain(11, "hello")
        bot["author"] = {"id": "alex", "bot": True}
        consume_replies(
            self.state,
            [plain(10, "Effort 3", author="stranger"), bot],
            NOW + timedelta(minutes=15),
        )
        self.assertFalse(s["feedback"])

    # --- none pending ---------------------------------------------------
    def test_no_pending_checkin_ignores_general_chat(self):
        consume_replies(
            self.state, [plain(10, "Felt amazing")], NOW + timedelta(minutes=15)
        )
        self.assertFalse(self.state["outbox"])
        self.assertFalse(self.state["processed_replies"])

    def test_message_before_checkin_or_after_window_is_ignored(self):
        s = self.run_session(sent_at=NOW)
        consume_replies(
            self.state, [plain(-5, "Off to the gym")], NOW + timedelta(minutes=15)
        )
        consume_replies(
            self.state, [plain(49 * 60, "Felt amazing")], NOW + timedelta(hours=50)
        )
        self.assertFalse(s["feedback"])

    def test_already_answered_checkin_is_not_pending(self):
        s = self.run_session()
        event = self.state["outbox"]["post:" + s["id"]]
        consume_replies(
            self.state,
            [plain(10, "Effort 3", parent=event["message_id"])],
            NOW + timedelta(minutes=15),
        )
        consume_replies(
            self.state, [plain(120, "What time is dinner?")], NOW + timedelta(hours=3)
        )
        self.assertEqual(len(s["feedback"]), 1)

    def test_unsent_checkin_is_not_pending(self):
        discover(self.state, [workout()], self.a, NOW)
        prompts(self.state, [workout()], self.a, NOW)
        self.assertEqual(pending_checkins(self.state, NOW + timedelta(minutes=10)), {})

    # --- multiple pending -----------------------------------------------
    def test_multiple_pending_asks_once_and_holds_messages(self):
        run, lift = self.run_session(), self.lift_session()
        before = set(self.state["outbox"])
        consume_replies(
            self.state,
            [plain(10, "Felt amazing"), plain(11, "Knee was fine")],
            NOW + timedelta(minutes=15),
        )
        self.assertFalse(run["feedback"])
        self.assertFalse(lift["feedback"])
        ((key, question),) = self.new_outbox(before).items()
        self.assertTrue(key.startswith("clarify:"))
        self.assertIn("A: Tuesday Oct 27 lift", question["content"])
        self.assertIn("B: Tuesday Oct 27 run", question["content"])
        self.assertFalse(question["proactive"])
        held = routing(self.state)["unassigned"]
        self.assertEqual(
            sorted(v["reason"] for v in held.values()), ["awaiting_clarification"] * 2
        )

    def test_label_answer_attaches_all_held_messages(self):
        run, lift = self.run_session(), self.lift_session()
        consume_replies(
            self.state,
            [plain(10, "Felt amazing"), plain(11, "Effort 6")],
            NOW + timedelta(minutes=15),
        )
        before = set(self.state["outbox"])
        consume_replies(
            self.state, [plain(20, "Tuesday run")], NOW + timedelta(minutes=25)
        )
        self.assertEqual(
            [f["text"] for f in run["feedback"]], ["Felt amazing", "Effort 6"]
        )
        self.assertFalse(lift["feedback"])
        self.assertFalse(routing(self.state)["unassigned"])
        (ack,) = self.new_outbox(before).values()
        self.assertIn("Saved your 2 messages to Tuesday's run", ack["content"])
        # The answer itself is not feedback.
        self.assertEqual(len(run["feedback"]), 2)

    def test_letter_answer_and_ambiguous_label_rejected(self):
        run, lift = self.run_session(), self.lift_session()
        consume_replies(
            self.state, [plain(10, "Felt amazing")], NOW + timedelta(minutes=15)
        )
        consume_replies(
            self.state, [plain(12, "Tuesday")], NOW + timedelta(minutes=15)
        )  # matches both: held, not chosen
        self.assertFalse(run["feedback"])
        self.assertFalse(lift["feedback"])
        consume_replies(self.state, [plain(14, "a")], NOW + timedelta(minutes=15))
        self.assertEqual(
            [f["text"] for f in lift["feedback"]], ["Felt amazing", "Tuesday"]
        )

    def test_reply_to_candidate_checkin_resolves_question(self):
        self.run_session()
        lift = self.lift_session()
        consume_replies(
            self.state, [plain(10, "Felt amazing")], NOW + timedelta(minutes=15)
        )
        parent = self.state["outbox"]["post:" + lift["id"]]["message_id"]
        before = set(self.state["outbox"])
        consume_replies(
            self.state,
            [plain(20, "This one, effort 7", parent=parent)],
            NOW + timedelta(minutes=25),
        )
        self.assertEqual(
            [f["text"] for f in lift["feedback"]],
            ["Felt amazing", "This one, effort 7"],
        )
        (ack,) = self.new_outbox(before).values()
        self.assertIn("also saved your earlier message", ack["content"])

    def test_unanswered_question_expires_and_leaves_messages_unassigned(self):
        run, lift = self.run_session(), self.lift_session()
        consume_replies(
            self.state, [plain(10, "Felt amazing")], NOW + timedelta(minutes=15)
        )
        consume_replies(self.state, [plain(50 * 60, "B")], NOW + timedelta(hours=51))
        self.assertFalse(run["feedback"])
        self.assertFalse(lift["feedback"])
        reasons = [v["reason"] for v in routing(self.state)["unassigned"].values()]
        self.assertEqual(reasons, ["clarification_unanswered"])

    # --- undo -----------------------------------------------------------
    def test_wrong_undoes_last_auto_attach(self):
        s = self.run_session()
        consume_replies(
            self.state, [plain(10, "Felt amazing")], NOW + timedelta(minutes=15)
        )
        ack_key = routing(self.state)["auto"][-1]["ack_key"]
        self.state["outbox"][ack_key].update(
            status="sent", message_id=snowflake(NOW + timedelta(minutes=16))
        )
        before = set(self.state["outbox"])
        consume_replies(self.state, [plain(30, "Wrong")], NOW + timedelta(minutes=35))
        self.assertFalse(s["feedback"])
        self.assertEqual(s["review_status"], "awaiting_post_workout_feedback")
        ((mid, entry),) = routing(self.state)["unassigned"].items()
        self.assertEqual((entry["reason"], entry["text"]), ("undone", "Felt amazing"))
        self.assertEqual(self.state["processed_replies"][mid], "unassigned")
        (undo_ack,) = self.new_outbox(before).values()
        self.assertTrue(
            undo_ack["content"].startswith(
                "Undone: removed that message from Tuesday's run"
            )
        )
        # The check-in is open again, and "wrong" was never saved as feedback.
        self.assertIn(
            s["id"], pending_checkins(self.state, NOW + timedelta(minutes=40))
        )

    def test_wrong_cancels_an_undelivered_ack(self):
        self.run_session()
        consume_replies(
            self.state, [plain(10, "Felt amazing")], NOW + timedelta(minutes=15)
        )
        consume_replies(self.state, [plain(12, "wrong")], NOW + timedelta(minutes=15))
        self.assertEqual(
            self.state["outbox"][routing(self.state)["auto"][-1]["ack_key"]]["status"],
            "expired",
        )

    def test_wrong_outside_window_or_with_nothing_to_undo_is_ignored(self):
        s = self.run_session()
        consume_replies(self.state, [plain(5, "wrong")], NOW + timedelta(minutes=6))
        self.assertFalse(s["feedback"])  # never saved as feedback
        consume_replies(
            self.state, [plain(10, "Felt amazing")], NOW + timedelta(minutes=15)
        )
        consume_replies(
            self.state, [plain(10 + 25 * 60, "wrong")], NOW + timedelta(hours=26)
        )
        self.assertEqual([f["text"] for f in s["feedback"]], ["Felt amazing"])

    def test_second_wrong_does_not_undo_older_attachments(self):
        s = self.run_session()
        consume_replies(
            self.state, [plain(10, "Felt amazing")], NOW + timedelta(minutes=15)
        )
        consume_replies(
            self.state,
            [plain(12, "wrong"), plain(13, "wrong")],
            NOW + timedelta(minutes=15),
        )
        self.assertFalse(s["feedback"])
        self.assertEqual(len(routing(self.state)["auto"]), 1)

    # --- idempotency and delivery ---------------------------------------
    def test_rerun_with_same_messages_is_idempotent(self):
        s = self.run_session()
        msgs = [plain(10, "Felt amazing"), plain(11, "Effort 3")]
        consume_replies(self.state, msgs, NOW + timedelta(minutes=15))
        snapshot = copy.deepcopy(self.state)
        consume_replies(self.state, msgs, NOW + timedelta(minutes=20))
        self.assertEqual(self.state, snapshot)
        self.assertEqual(len(s["feedback"]), 2)

    def test_rerun_of_ambiguous_message_does_not_ask_twice(self):
        self.run_session()
        self.lift_session()
        msg = plain(10, "Felt amazing")
        consume_replies(self.state, [msg], NOW + timedelta(minutes=15))
        consume_replies(self.state, [msg], NOW + timedelta(minutes=20))
        self.assertEqual(sum(k.startswith("clarify:") for k in self.state["outbox"]), 1)

    def test_tick_twice_sends_one_ack(self):
        self.run_session()
        store = MemoryStore(self.state, [workout()])
        api = FakeAPI()
        api.history.append(plain(10, "Felt amazing"))
        later = NOW + timedelta(minutes=15)
        tick(store, api, later)
        tick(store, api, later)
        acks = [e for e in api.sent if not e["proactive"]]
        self.assertEqual(len(acks), 1)
        self.assertIn("Saved that to Tuesday's run", acks[0]["content"])
        saved = store.load()[STATE_KEY]
        session = next(s for s in saved["sessions"].values() if s["kind"] == "run")
        self.assertEqual(len(session["feedback"]), 1)

    def test_dry_run_tick_saves_nothing(self):
        self.run_session()
        store = MemoryStore(self.state, [workout()])
        api = FakeAPI()
        api.history.append(plain(10, "Felt amazing"))
        tick(store, api, NOW + timedelta(minutes=15), dry_run=True)
        self.assertFalse(store.saves)
        self.assertFalse(api.sent)

    def test_acks_and_questions_respect_quiet_hours(self):
        self.run_session()
        self.lift_session()
        consume_replies(
            self.state, [plain(10, "Felt amazing")], NOW + timedelta(minutes=15)
        )
        night = datetime(2026, 10, 28, 7, tzinfo=UTC)  # midnight Pacific
        api = FakeAPI()
        deliver(self.state, api, MemoryStore(self.state), night, "America/Los_Angeles")
        self.assertEqual(api.sent, [])


class BackfillTests(Fixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.run_session()

    def test_lists_only_unambiguous_plain_messages(self):
        self.lift_session()
        msgs = [plain(-30, "before any check-in"), plain(10, "ambiguous: two open")]
        mapped, skipped = backfill_candidates(
            copy.deepcopy(self.state), msgs, NOW + timedelta(days=3)
        )
        self.assertEqual(mapped, [])
        self.assertEqual(skipped["ambiguous"], 1)
        self.assertEqual(skipped["no_open_checkin"], 1)

    def test_maps_single_pending_and_is_idempotent(self):
        msgs = [
            plain(10, "Felt amazing"),
            plain(12, "Effort 3"),
            plain(600, "unrelated chat"),
        ]
        work = copy.deepcopy(self.state)
        mapped, skipped = backfill_candidates(work, msgs, NOW + timedelta(days=3))
        self.assertEqual(
            [m["feedback"]["text"] for m in mapped], ["Felt amazing", "Effort 3"]
        )
        self.assertEqual(mapped[0]["session"], "Tuesday's run (Oct 27)")
        self.assertEqual(skipped["no_open_checkin"], 1)
        again, _ = backfill_candidates(work, msgs, NOW + timedelta(days=3))
        self.assertEqual(again, [])

    def test_script_writes_nothing_without_commit(self):
        self.state["cursor"] = snowflake(NOW + timedelta(days=1))
        store = MemoryStore(self.state)
        api = FakeAPI()
        api.history.append(plain(10, "Felt amazing"))
        report = backfill_run(
            store, api, NOW + timedelta(days=2), days=14, commit=False
        )
        self.assertEqual((report["status"], len(report["mapped"])), ("dry_run", 1))
        self.assertFalse(store.saves)
        self.assertFalse(api.sent)
        report = backfill_run(store, api, NOW + timedelta(days=2), days=14, commit=True)
        self.assertEqual(len(store.saves), 1)
        self.assertFalse(api.sent)
        session = next(s for s in store.load()[STATE_KEY]["sessions"].values())
        self.assertEqual(session["feedback"][0]["routing"], "backfill_unthreaded")

    def test_script_skips_messages_after_live_cursor(self):
        store = MemoryStore(self.state)
        api = FakeAPI()  # cursor '1': everything is still live
        api.history.append(plain(10, "Felt amazing"))
        report = backfill_run(store, api, NOW + timedelta(days=2), commit=False)
        self.assertEqual(report["mapped"], [])


if __name__ == "__main__":
    unittest.main()
