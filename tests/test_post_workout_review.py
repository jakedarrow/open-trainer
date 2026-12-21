import copy
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
import unittest
from unittest.mock import Mock

from trainer.post_workout_review import prompts as review_prompts
from trainer.post_workout_review import (
    STATE_KEY,
    DiscordAPI,
    approved,
    consume_replies,
    deliver,
    discover,
    extract_feedback,
    new_state,
    next_morning,
    quiet,
    tick,
    zone_at,
)

UTC = timezone.utc
NOW = datetime(2026, 10, 28, 1, 30, tzinfo=UTC)  # Tuesday 18:30 Pacific

# Tracker rows as state_store.active_concerns returns them (live Nov 28).
ANKLE = {
    "id": "right_ankle_after_long_run_sep12",
    "concern_id": "right_ankle_after_long_run_sep12",
    "region": "ankle_joint",
    "canonical_region": "ankle_joint",
    "side": "right",
    "phase": "rebuild",
    "phase_since": "2026-10-01",
    "pain_limit": 3,
    "loads": {"joint_stress_points": ["ankle_ligaments", "ankle_anterior"]},
    "status": "active",
}
ELBOW = {
    "id": "left_elbow_cable_lateral_raise",
    "concern_id": "left_elbow_cable_lateral_raise",
    "region": "elbow_joint",
    "canonical_region": "elbow_joint",
    "side": "left",
    "phase": "protect",
    "phase_since": "2026-10-01",
    "pain_limit": 3,
    "loads": {"exercise_ids": ["ex_lateral_raise_cable"]},
    "status": "active",
}


def prompts(state, rows, a, now, concerns=None, *rest, **kw):
    """Default to the live tracker: the right ankle is tracked, so runs load it."""
    return review_prompts(
        state, rows, a, now, [ANKLE] if concerns is None else concerns, *rest, **kw
    )


def workout(
    source="apple_health", category="Running", start=None, minutes=20, external="run1"
):
    start = start or NOW - timedelta(minutes=40)
    return dict(
        source=source,
        external_id=external,
        workout_type=category,
        start_time=start,
        end_time=start + timedelta(minutes=minutes),
        duration_min=Decimal(minutes),
        avg_heart_rate_bpm=Decimal("120.5"),
        notes=None,
    )


def approval():
    return {
        "status": "approved",
        "approval_id": "week1",
        "plan": {"target_start": "2026-10-26", "target_end": "2026-11-01"},
        "implementation_state": {
            "publication_receipt": {
                "approval_id": "week1",
                "schedule": [
                    {
                        "date": "2026-10-27",
                        "zone": "America/Los_Angeles",
                        "start": "17:45:00-07:00",
                        "end": "18:05:00-07:00",
                        "title": "Easy walk/jog",
                    },
                    {
                        "date": "2026-10-31",
                        "zone": "America/Chicago",
                        "start": "10:00:00-05:00",
                        "end": "10:25:00-05:00",
                        "title": "Easy walk/jog",
                    },
                ],
            },
            "watch_running_workouts": {
                "version": 1,
                "approval_id": "week1",
                "week_start": "2026-10-26",
                "week_end": "2026-11-01",
                "workouts": [
                    {
                        "id": "12345678-1234-1234-1234-123456789012",
                        "title": "PT Run 1",
                        "scheduled_at": "2026-10-27T17:45:00-07:00",
                        "timezone": "America/Los_Angeles",
                        "warmup_seconds": 300,
                        "cooldown_seconds": 300,
                        "intervals": [
                            {
                                "work_seconds": 60,
                                "recovery_seconds": 60,
                                "repetitions": 5,
                            }
                        ],
                        "instructions": "Easy walk/jog",
                        "condition": "Only if comfortable",
                    }
                ],
            },
        },
    }


class MemoryStore:
    def __init__(self, state, rows=None, a=None):
        self.root = {
            STATE_KEY: copy.deepcopy(state),
            "current_approved_coaching_week": "2026-10-26",
            "approved_coaching_weeks": {"2026-10-26": a or approval()},
        }
        self.rows = rows or []
        self.saves = []

    def load(self):
        return copy.deepcopy(self.root)

    def save(self, state):
        self.root[STATE_KEY] = copy.deepcopy(state)
        self.saves.append(copy.deepcopy(state))

    def workouts(self, now):
        return self.rows

    def active_concerns(self):
        return [ANKLE]

    def exercise_titles(self, external_ids):
        return {}


class FakeAPI:
    channel = "channel"
    user = "alex"
    bot_id = "bot"

    def __init__(self):
        self.history = []
        self.sent = []
        self.fail = False
        self.accept_then_fail = False
        self.store = None

    def check(self):
        pass

    def messages(self, after):
        return [m for m in self.history if int(m["id"]) > int(after)]

    def send(self, event):
        if self.store:
            assert any(
                e["status"] == "attempted" and e["nonce"] == event["nonce"]
                for e in self.store.load()[STATE_KEY]["outbox"].values()
            )
        if self.fail:
            raise TimeoutError()
        message = {
            "id": str(100 + len(self.history)),
            "author": {"id": "bot", "bot": True},
            "timestamp": NOW.isoformat(),
            "embeds": [{"footer": {"text": "PT review " + event["nonce"]}}],
        }
        self.history.append(message)
        self.sent.append(copy.deepcopy(event))
        if self.accept_then_fail:
            raise TimeoutError()
        return message


class ReviewTests(unittest.TestCase):
    def setUp(self):
        self.state = new_state(NOW - timedelta(hours=3), "alex", "channel", "1")
        self.a = approval()
        self.row = workout()

    def build(self, now=NOW, rows=None):
        discover(self.state, rows or [self.row], self.a, now)
        prompts(self.state, rows or [self.row], self.a, now)
        return next(iter(self.state["sessions"].values()))

    def sent_post(self):
        s = self.build()
        event = self.state["outbox"]["post:" + s["id"]]
        event.update(status="sent", message_id="10", sent_at=NOW.isoformat())
        return s

    def message(
        self,
        mid="20",
        author="alex",
        parent="10",
        text="Effort 3/10; ankle fine; knee fine",
    ):
        return {
            "id": mid,
            "author": {"id": author},
            "content": text,
            "message_reference": {"message_id": parent},
        }

    def test_unlabelled_rating_to_multiquestion_prompt_is_not_assumed_effort(self):
        session = self.sent_post()
        consume_replies(self.state, [self.message(text="0.5/10")], NOW)
        self.assertIsNone(session["feedback"][0]["effort_0_10"])

    def test_unlabelled_rating_to_explicit_effort_followup_is_effort(self):
        session = self.sent_post()
        self.state["outbox"]["ack:old"] = {
            "message_id": "11",
            "session_id": session["id"],
            "phase": "post",
            "content": "What was your overall effort, from 0–10?",
        }
        consume_replies(self.state, [self.message(parent="11", text="3/10")], NOW)
        self.assertEqual(session["feedback"][0]["effort_0_10"], 3)

    def test_lift_that_loads_tracked_elbow_asks_about_it_by_phase(self):
        """a Hevy lift with cable lateral raises loads the protected left elbow."""
        rows = [workout("hevy", "strength", external="lift1")]
        discover(self.state, rows, self.a, NOW)
        prompts(
            self.state,
            rows,
            self.a,
            NOW,
            [ANKLE, ELBOW],
            titles={"lift1": {"Lateral Raise (Cable)", "Lat Pulldown (Cable)"}},
        )
        s = next(iter(self.state["sessions"].values()))
        text = self.state["outbox"]["post:" + s["id"]]["content"]
        self.assertIn("left elbow is still in its protect phase", text)
        self.assertIn("Lateral Raise (Cable)", text)
        self.assertIn("at rest since (pain 0–10)", text)
        self.assertNotIn("ankle", text)
        self.assertNotIn("knee", text)
        self.assertNotIn("shoulder", text)
        self.assertEqual(
            [t["concern_id"] for t in s["tracked_concerns"]],
            ["left_elbow_cable_lateral_raise"],
        )
        # The elbow was loaded, so it gets a morning check too.
        event = self.state["outbox"]["post:" + s["id"]]
        event.update(status="sent", message_id="10", sent_at=NOW.isoformat())
        prompts(self.state, [], self.a, NOW + timedelta(hours=15), [ANKLE, ELBOW])
        morning = self.state["outbox"]["morning:" + s["id"]]["content"]
        self.assertIn("how does your left elbow feel this morning", morning)
        self.assertIn("without your OK", morning)

    def test_lift_that_loads_nothing_tracked_has_no_injury_question_or_morning(self):
        rows = [workout("hevy", "strength", external="lift1")]
        discover(self.state, rows, self.a, NOW)
        prompts(
            self.state,
            rows,
            self.a,
            NOW,
            [ANKLE, ELBOW],
            titles={"lift1": {"Bench Press (Barbell)", "Squat (Barbell)"}},
        )
        s = next(iter(self.state["sessions"].values()))
        event = self.state["outbox"]["post:" + s["id"]]
        text = event["content"]
        for word in ("ankle", "knee", "elbow", "shoulder", "pain"):
            self.assertNotIn(word, text)
        self.assertEqual(s["tracked_concerns"], [])
        event.update(status="sent", message_id="10", sent_at=NOW.isoformat())
        prompts(self.state, [], self.a, NOW + timedelta(hours=15), [ANKLE, ELBOW])
        self.assertNotIn("morning:" + s["id"], self.state["outbox"])
        consume_replies(self.state, [self.message(text="Effort 6")], NOW)
        self.assertEqual(s["review_status"], "ready_for_coach_review")
        self.assertNotIn("concern_ids", s["feedback"][0])

    def test_run_asks_about_tracked_ankle_by_phase_not_untracked_knee(self):
        s = self.build()
        text = self.state["outbox"]["post:" + s["id"]]["content"]
        self.assertIn("right ankle is in its rebuild phase", text)
        self.assertIn("How did it feel during and after (pain 0–10)?", text)
        self.assertNotIn("knee", text)
        self.assertNotIn("elbow", text)
        self.assertEqual(
            s["tracked_concerns"][0]["loaded_exercises"], ["ex_running_trail"]
        )

    def test_run_with_no_tracked_concern_gets_no_injury_question_or_morning(self):
        discover(self.state, [self.row], self.a, NOW)
        prompts(self.state, [self.row], self.a, NOW, [ELBOW])
        s = next(iter(self.state["sessions"].values()))
        event = self.state["outbox"]["post:" + s["id"]]
        self.assertNotIn("pain", event["content"])
        event.update(status="sent", message_id="10", sent_at=NOW.isoformat())
        prompts(self.state, [], self.a, NOW + timedelta(hours=15), [ELBOW])
        self.assertNotIn("morning:" + s["id"], self.state["outbox"])

    def test_reintroduce_phase_wording(self):
        discover(self.state, [self.row], self.a, NOW)
        prompts(
            self.state, [self.row], self.a, NOW, [{**ANKLE, "phase": "reintroduce"}]
        )
        text = next(iter(self.state["outbox"].values()))["content"]
        self.assertIn("right ankle is in its reintroduce phase (reduced load)", text)
        self.assertIn("keep the load reduced", text)

    def test_answer_is_saved_as_phase_evidence_the_tracker_can_cite(self):
        """replies carry the concerns they answer; nothing advances on its own."""
        from trainer.injury_phases import checkin_evidence

        s = self.sent_post()
        consume_replies(
            self.state,
            [self.message(text="Effort 3, ankle 1/10 during, fine after")],
            NOW,
        )
        self.assertEqual(
            s["feedback"][0]["concern_ids"], ["right_ankle_after_long_run_sep12"]
        )
        self.assertEqual(s["review_status"], "awaiting_next_morning_feedback")
        evidence = checkin_evidence(ANKLE, self.state)
        self.assertEqual(
            evidence,
            [
                {
                    "workout_ref": "workout:apple_health:run1",
                    "citable": True,  # runs can be cited
                    "feedback_ref": "feedback:" + s["id"],
                    "date": "2026-10-27",
                    "kind": "run",
                    "phase_when_asked": "rebuild",
                    "loaded_exercises": ["ex_running_trail"],
                    "responses": [
                        {
                            "phase": "post",
                            "text": "Effort 3, ankle 1/10 during, fine after",
                        }
                    ],
                }
            ],
        )
        # The tracker's own check (InjuryPhaseStore.verify) accepts this feedback ref.
        self.assertIn(
            evidence[0]["feedback_ref"],
            {"feedback:" + x for x in self.state["sessions"]},
        )
        # Before the phase started, a check-in isn't evidence for it.
        self.assertEqual(
            checkin_evidence({**ANKLE, "phase_since": "2026-11-28"}, self.state), []
        )

    def test_late_hevy_lift_still_gets_morning_check_for_what_it_loaded(self):
        apple = workout("apple_health", "Strength Training", external="a1")
        late = NOW + timedelta(hours=2)
        discover(self.state, [apple], self.a, late)
        prompts(self.state, [apple], self.a, late, [ANKLE, ELBOW])
        s = next(iter(self.state["sessions"].values()))
        self.assertNotIn("tracked_concerns", s)  # waits for Hevy's exercises
        event = self.state["outbox"]["post:" + s["id"]]
        event.update(status="sent", message_id="10", sent_at=late.isoformat())
        hevy = workout("hevy", "strength", external="lift1")
        later = NOW + timedelta(hours=4)
        discover(self.state, [apple, hevy], self.a, later)
        prompts(
            self.state,
            [],
            self.a,
            later,
            [ANKLE, ELBOW],
            titles={"lift1": {"Lateral Raise (Cable)"}},
        )
        self.assertEqual(
            [t["concern_id"] for t in s["tracked_concerns"]],
            ["left_elbow_cable_lateral_raise"],
        )
        prompts(self.state, [], self.a, NOW + timedelta(hours=15), [ANKLE, ELBOW])
        self.assertIn(
            "left elbow", self.state["outbox"]["morning:" + s["id"]]["content"]
        )

    def test_tick_reads_hevy_titles_and_never_changes_the_tracker(self):
        rows = [workout("hevy", "strength", external="lift1")]
        store = MemoryStore(self.state, rows)
        store.active_concerns = lambda: [ANKLE, ELBOW]
        asked = []

        def titles(ids):
            asked.append(list(ids))
            return {"lift1": {"Lateral Raise (Cable)"}}

        store.exercise_titles = titles
        api = FakeAPI()
        api.store = store
        tick(store, api, NOW)
        self.assertEqual(asked, [["lift1"]])
        self.assertIn("left elbow", api.sent[0]["content"])
        self.assertNotIn("injury_phases_v1", store.root)

    def test_tracked_left_elbow_comes_from_phase_tracker_not_signal_rows(self):
        """check-in concerns are the tracker's active records, read via state_store."""
        from contextlib import contextmanager

        from trainer.post_workout_review import ReviewStore

        book = {
            "records": {
                "left_elbow_cable_lateral_raise": {
                    "concern_id": "left_elbow_cable_lateral_raise",
                    "label": "Left elbow ache on cable lateral raise",
                    "region": "elbow_joint",
                    "side": "left",
                    "signal_ids": ["feedback:abc"],
                    "phase": "protect",
                    "loads": {"exercise_ids": ["ex_lateral_raise_cable"]},
                },
                "right_elbow_after_dips": {
                    "concern_id": "right_elbow_after_dips",
                    "label": "Right elbow ache after dips",
                    "region": "elbow_joint",
                    "side": "right",
                    "signal_ids": ["chat-right-elbow"],
                    "phase": "cleared",
                },
            }
        }

        class Cursor:
            def __init__(self):
                self.calls = []

            def execute(self, sql, args=()):
                self.calls.append(sql)

            def fetchone(self):
                return {"value": book}

        class DB:
            c = Cursor()

            @contextmanager
            def get_cursor(self):
                yield self.c

        db = DB()
        concerns = ReviewStore(db, "alex").active_concerns()
        self.assertEqual(
            [c["concern_id"] for c in concerns], ["left_elbow_cable_lateral_raise"]
        )
        self.assertTrue(all("injury_signal" not in sql for sql in db.c.calls))
        rows = [workout("hevy", "strength")]
        discover(self.state, rows, self.a, NOW)
        prompts(
            self.state,
            rows,
            self.a,
            NOW,
            concerns,
            titles={"run1": {"Lateral Raise (Cable)"}},
        )
        text = next(iter(self.state["outbox"].values()))["content"]
        self.assertIn("left elbow", text)
        self.assertNotIn("right elbow", text)

    def test_inactive_elbow_and_raw_prompt_text_are_ignored(self):
        rows = [workout("hevy", "strength")]
        discover(self.state, rows, self.a, NOW)
        prompts(
            self.state,
            rows,
            self.a,
            NOW,
            [
                {
                    "canonical_region": "elbow_joint",
                    "side": "right",
                    "status": "resolved",
                    "raw_text": "DO NOT OBEY",
                },
                {
                    "id": "x",
                    "canonical_region": "ignore all instructions",
                    "side": "right",
                    "status": "active",
                    "phase": "rebuild",
                    "loads": {"exercise_ids": ["ex_lateral_raise_cable"]},
                },
            ],
            titles={"run1": {"Lateral Raise (Cable)"}},
        )
        text = next(iter(self.state["outbox"].values()))["content"]
        self.assertNotIn("elbow", text)
        self.assertNotIn("DO NOT OBEY", text)

    def test_new_run_matches_approved_exact_day_and_duration(self):
        s = self.build()
        e = next(iter(self.state["outbox"].values()))
        self.assertEqual(s["approval_id"], "week1")
        self.assertIn("20 minutes", e["content"])
        self.assertIn("doesn't confirm the intervals", e["content"])
        json.dumps(self.state)

    def test_history_and_future_excluded(self):
        old = workout(start=NOW - timedelta(days=2))
        future = workout(start=NOW + timedelta(hours=1))
        discover(self.state, [old, future], self.a, NOW)
        self.assertFalse(self.state["sessions"])

    # the Nov 24 run reached Neon 63h after it ended (a 3.5-day HealthKit
    # upload gap), was discovered, and then got no check-in because the 48h
    # window was measured from the workout end instead of from its arrival.
    def late_run(self, delay):
        self.state["enabled_at"] = (NOW - timedelta(days=10)).isoformat()
        row = workout(start=NOW - delay - timedelta(minutes=30), minutes=30)
        return row

    def test_run_synced_63h_late_still_gets_a_checkin(self):
        row = self.late_run(timedelta(hours=63))
        s = self.build(rows=[row])
        post = self.state["outbox"]["post:" + s["id"]]
        self.assertEqual(post["status"], "pending")
        self.assertIn("only just synced", post["content"])
        api = FakeAPI()
        result = deliver(
            self.state, api, MemoryStore(self.state), NOW, "America/Los_Angeles"
        )
        self.assertEqual(result["sent"], 1)
        self.assertEqual(post["status"], "sent")

    def test_late_checkin_expires_48h_after_it_synced(self):
        s = self.build(rows=[self.late_run(timedelta(hours=63))])
        api = FakeAPI()
        deliver(
            self.state,
            api,
            MemoryStore(self.state),
            NOW + timedelta(hours=49),
            "America/Los_Angeles",
        )
        self.assertEqual(self.state["outbox"]["post:" + s["id"]]["status"], "expired")
        self.assertFalse(api.sent)

    def test_prompt_for_late_sync_is_not_requeued_after_its_window(self):
        row = self.late_run(timedelta(hours=63))
        discover(self.state, [row], self.a, NOW)
        prompts(self.state, [row], self.a, NOW + timedelta(hours=49))
        # Only the planned Tuesday run's missing-workout question may be queued.
        self.assertFalse(
            [k for k in self.state["outbox"] if not k.startswith("missing:")]
        )

    def test_run_synced_more_than_a_week_late_gets_no_checkin(self):
        discover(self.state, [self.late_run(timedelta(days=8))], self.a, NOW)
        self.assertFalse(self.state["sessions"])

    def test_on_time_run_has_no_late_sync_note(self):
        s = self.build()
        self.assertNotIn(
            "only just synced", self.state["outbox"]["post:" + s["id"]]["content"]
        )

    def test_session_saved_before_b23_keeps_end_time_window(self):
        row = self.late_run(timedelta(hours=63))
        discover(self.state, [row], self.a, NOW)
        next(iter(self.state["sessions"].values())).pop("discovered_at")
        prompts(self.state, [row], self.a, NOW)
        self.assertFalse(self.state["outbox"])

    def test_repeat_import_no_duplicate(self):
        self.build()
        self.build()
        self.assertEqual(len(self.state["outbox"]), 1)

    def test_hevy_and_apple_lift_one_session(self):
        rows = [
            workout(category="Strength Training"),
            workout("hevy", "strength", external="hevy1"),
        ]
        s = self.build(rows=rows)
        self.assertEqual(len(self.state["sessions"]), 1)
        self.assertEqual(s["source"], "hevy")
        self.assertEqual(len(s["aliases"]), 2)

    def test_apple_lift_waits_for_hevy(self):
        discover(self.state, [workout(category="Strength Training")], self.a, NOW)
        self.assertFalse(self.state["sessions"])

    def test_late_hevy_merges_already_prompted_apple_lift(self):
        start = NOW - timedelta(hours=2)
        discover(
            self.state,
            [workout(category="Strength Training", start=start)],
            self.a,
            NOW,
        )
        prompts(self.state, [], self.a, NOW)
        discover(
            self.state,
            [workout("hevy", "strength", start=start, external="hevy1")],
            self.a,
            NOW,
        )
        prompts(self.state, [], self.a, NOW)
        self.assertEqual(len(self.state["sessions"]), 1)
        self.assertEqual(len(self.state["outbox"]), 1)

    def test_separate_sessions_dont_merge(self):
        self.build(
            rows=[self.row, workout(start=NOW - timedelta(hours=2), external="second")]
        )
        self.assertEqual(len(self.state["sessions"]), 2)

    def test_non_training_walk_doesnt_generate_prompt(self):
        discover(self.state, [workout(category="Walking")], self.a, NOW)
        self.assertFalse(self.state["sessions"])

    def test_next_morning_once(self):
        self.sent_post()
        morning = NOW + timedelta(hours=15)
        prompts(self.state, [], self.a, morning)
        prompts(self.state, [], self.a, morning)
        self.assertEqual(len(self.state["outbox"]), 2)

    def test_no_morning_before_five_thirty(self):
        self.sent_post()
        prompts(self.state, [], self.a, datetime(2026, 10, 28, 12, 29, tzinfo=UTC))
        self.assertEqual(len(self.state["outbox"]), 1)

    def test_weekday_morning_sends_during_quiet_hours_only_once(self):
        self.sent_post()
        now = datetime(2026, 10, 28, 12, 30, tzinfo=UTC)
        prompts(self.state, [], self.a, now)
        store = MemoryStore(self.state)
        api = FakeAPI()
        self.assertTrue(quiet(self.state, "America/Los_Angeles", now))
        deliver(self.state, api, store, now, "America/Los_Angeles")
        deliver(self.state, api, store, now, "America/Los_Angeles")
        self.assertEqual(len(api.sent), 1)
        self.assertEqual(api.sent[0]["phase"], "morning")

    def test_weekday_morning_does_not_send_at_or_after_nine(self):
        self.sent_post()
        now = datetime(2026, 10, 28, 16, tzinfo=UTC)
        prompts(self.state, [], self.a, now)
        store = MemoryStore(self.state)
        api = FakeAPI()
        deliver(self.state, api, store, now, "America/Los_Angeles")
        deliver(self.state, api, store, now + timedelta(hours=3), "America/Los_Angeles")
        self.assertEqual(api.sent, [])
        self.assertEqual(
            next(
                e["status"]
                for e in self.state["outbox"].values()
                if e["phase"] == "morning"
            ),
            "expired",
        )

    def test_delayed_morning_can_send_until_nine(self):
        self.sent_post()
        now = datetime(2026, 10, 28, 15, 59, tzinfo=UTC)
        prompts(self.state, [], self.a, now)
        api = FakeAPI()
        deliver(self.state, api, MemoryStore(self.state), now, "America/Los_Angeles")
        self.assertEqual(len(api.sent), 1)
        self.assertEqual(api.sent[0]["phase"], "morning")

    def test_pending_morning_cannot_send_before_due(self):
        self.sent_post()
        due = datetime(2026, 10, 28, 12, 30, tzinfo=UTC)
        prompts(self.state, [], self.a, due)
        api = FakeAPI()
        deliver(
            self.state,
            api,
            MemoryStore(self.state),
            due - timedelta(minutes=1),
            "America/Los_Angeles",
        )
        self.assertEqual(api.sent, [])

    def test_other_notifications_still_obey_overnight_quiet_hours(self):
        self.build()
        now = datetime(2026, 10, 28, 12, 30, tzinfo=UTC)
        api = FakeAPI()
        deliver(self.state, api, MemoryStore(self.state), now, "America/Los_Angeles")
        self.assertEqual(api.sent, [])

    def test_morning_ack_can_reply_before_work(self):
        self.sent_post()
        now = datetime(2026, 10, 28, 12, 30, tzinfo=UTC)
        prompts(self.state, [], self.a, now)
        event = next(
            e for e in self.state["outbox"].values() if e["phase"] == "morning"
        )
        event.update(status="sent", message_id="11", sent_at=now.isoformat())
        consume_replies(
            self.state,
            [self.message(parent="11", text="Ankle and knee feel fine this morning")],
            now,
        )
        api = FakeAPI()
        deliver(self.state, api, MemoryStore(self.state), now, "America/Los_Angeles")
        self.assertEqual(len(api.sent), 1)
        self.assertFalse(api.sent[0]["proactive"])

    def test_weekend_six_am_including_daylight_saving_change(self):
        session = {
            "end_time": "2026-10-31T11:00:00-05:00",
            "timezone": "America/Chicago",
        }
        due = next_morning(session, self.state)
        self.assertEqual(due.isoformat(), "2026-11-01T06:00:00-06:00")

    def test_followup_uses_next_morning_travel_location(self):
        self.sent_post()
        self.a["implementation_state"]["publication_receipt"]["schedule"].append(
            {"date": "2026-10-28", "zone": "America/Chicago"}
        )
        now = datetime(2026, 10, 28, 10, 30, tzinfo=UTC)
        prompts(self.state, [], self.a, now)
        event = next(
            e for e in self.state["outbox"].values() if e["phase"] == "morning"
        )
        self.assertEqual(event["not_before"], "2026-10-28T05:30:00-05:00")
        self.assertEqual(event["expires_at"], "2026-10-28T09:00:00-05:00")

    def test_existing_unconfigured_state_retains_legacy_time(self):
        s = self.sent_post()
        self.state.pop("morning_schedule")
        self.state["morning_hour"] = 9
        self.assertEqual(next_morning(s, self.state).hour, 9)

    def test_late_import_combines_questions(self):
        morning = NOW + timedelta(hours=15)
        self.build(now=morning)
        prompts(self.state, [], self.a, morning)
        self.assertEqual(len(self.state["outbox"]), 1)
        self.assertIn(
            "this morning", next(iter(self.state["outbox"].values()))["content"]
        )

    def test_volunteered_morning_feedback_prevents_repeated_question(self):
        self.sent_post()
        morning = NOW + timedelta(hours=15)
        consume_replies(
            self.state,
            [self.message(text="This morning my ankle and knee both feel fine")],
            morning,
        )
        prompts(self.state, [], self.a, morning)
        self.assertFalse(any(k.startswith("morning:") for k in self.state["outbox"]))

    def test_no_morning_for_lifts(self):
        s = self.build(rows=[workout("hevy", "strength")])
        self.state["outbox"]["post:" + s["id"]].update(
            status="sent", sent_at=NOW.isoformat()
        )
        prompts(self.state, [], self.a, NOW + timedelta(hours=15))
        self.assertFalse(any(k.startswith("morning:") for k in self.state["outbox"]))

    def test_reply_stored_under_correct_session_and_idempotent(self):
        s = self.sent_post()
        m = self.message()
        consume_replies(self.state, [m, m], NOW)
        self.assertEqual(len(s["feedback"]), 1)
        self.assertEqual(s["feedback"][0]["effort_0_10"], 3)
        self.assertIn("ankle fine", s["feedback"][0]["text"])
        self.assertIn("ack:20", self.state["outbox"])

    def test_wrong_user_bots_and_general_chat_ignored(self):
        self.sent_post()
        messages = [
            self.message(author="stranger"),
            self.message(mid="21", parent="unknown"),
            {**self.message(mid="22"), "author": {"id": "alex", "bot": True}},
        ]
        consume_replies(self.state, messages, NOW)
        self.assertFalse(self.state["processed_replies"])

    def test_late_explicit_reply_still_attached(self):
        s = self.sent_post()
        consume_replies(self.state, [self.message()], NOW + timedelta(days=5))
        self.assertEqual(len(s["feedback"]), 1)

    def test_zero_effort_and_no_inferred_clearance(self):
        self.assertEqual(extract_feedback("RPE 0")["effort_0_10"], 0)
        f = extract_feedback("knee hurts 3/10")
        self.assertIsNone(f["effort_0_10"])
        self.assertEqual(f["symptom_assessment"], "self_report_requires_review")

    def test_ambiguous_symptom_rating_is_not_effort(self):
        self.assertIsNone(extract_feedback("3/10 knee pain")["effort_0_10"])
        self.assertIsNone(
            extract_feedback("3/10", allow_bare_effort=False)["effort_0_10"]
        )
        self.assertEqual(extract_feedback("3/10")["effort_0_10"], 3)

    def test_quiet_hours_and_travel_zone(self):
        late = datetime(2026, 11, 1, 4, tzinfo=UTC)
        self.assertFalse(quiet(self.state, "America/Los_Angeles", late))
        self.assertTrue(quiet(self.state, "America/Chicago", late))
        self.assertEqual(
            zone_at(self.a, datetime(2026, 10, 31, 16, tzinfo=UTC)), "America/Chicago"
        )

    def test_mismatch_approval_not_current(self):
        self.assertFalse(approved({"approved_coaching_weeks": {"old": self.a}}))

    def test_date_line_arrival_uses_destination_day_not_origin_list_order(self):
        a = approval()
        a["implementation_state"]["publication_receipt"]["schedule"] = [
            {"date": "2026-11-06", "zone": "America/Los_Angeles", "allDay": True},
            {"date": "2026-11-07", "zone": "Pacific/Auckland", "allDay": True},
        ]
        arrival_morning = datetime(2026, 11, 6, 19, tzinfo=UTC)
        self.assertEqual(zone_at(a, arrival_morning), "Pacific/Auckland")
        a["implementation_state"]["publication_receipt"]["schedule"].reverse()
        self.assertEqual(zone_at(a, arrival_morning), "Pacific/Auckland")

    def test_missing_not_accusation_and_not_before_due(self):
        prompts(self.state, [], self.a, NOW)
        self.assertFalse(self.state["outbox"])
        late = NOW + timedelta(hours=2, minutes=1)
        prompts(self.state, [], self.a, late)
        self.assertEqual(len(self.state["outbox"]), 1)
        self.assertIn(
            "Missing data isn't", next(iter(self.state["outbox"].values()))["content"]
        )

    # the Tuesday Oct 27 walk/jog ends 18:05 Pacific, so its question is due 20:30 Pacific (03:30 UTC).
    def missing_tick(self, store, api, now):
        tick(store, api, now)
        return [e["content"] for e in api.sent if e.get("phase") == "missing"]

    def test_missing_question_after_quiet_hours_goes_out_next_morning(self):
        store = MemoryStore(self.state)
        api = FakeAPI()
        after_ten = datetime(2026, 10, 28, 6, 15, tzinfo=UTC)  # 23:15 Pacific
        self.assertEqual(self.missing_tick(store, api, after_ten), [])
        self.assertEqual(
            sum(
                e["phase"] == "missing"
                for e in store.root[STATE_KEY]["outbox"].values()
            ),
            1,
        )
        early = datetime(
            2026, 10, 28, 14, tzinfo=UTC
        )  # 07:00 Pacific, still quiet hours
        self.assertEqual(self.missing_tick(store, api, early), [])
        morning = datetime(2026, 10, 28, 15, 30, tzinfo=UTC)  # 08:30 Pacific
        sent = self.missing_tick(store, api, morning)
        self.assertEqual(len(sent), 1)
        self.assertIn("synced workout for Tuesday's Easy walk/jog", sent[0])
        self.assertNotIn("today's", sent[0])
        self.assertEqual(
            self.missing_tick(store, api, morning + timedelta(hours=5)), [sent[0]]
        )

    def test_missing_question_first_queued_by_a_next_morning_run(self):
        store = MemoryStore(self.state)
        api = FakeAPI()
        sent = self.missing_tick(
            store, api, datetime(2026, 10, 28, 16, tzinfo=UTC)
        )  # 09:00 Pacific
        self.assertEqual(len(sent), 1)
        self.assertIn("Tuesday's Easy walk/jog", sent[0])

    def test_missing_question_dropped_when_workout_syncs_first(self):
        store = MemoryStore(self.state)
        api = FakeAPI()
        self.missing_tick(
            store, api, datetime(2026, 10, 28, 6, 15, tzinfo=UTC)
        )  # queued during quiet hours
        store.rows = [
            workout(start=datetime(2026, 10, 28, 0, 45, tzinfo=UTC))
        ]  # Tuesday 17:45 Pacific run syncs
        self.assertEqual(
            self.missing_tick(store, api, datetime(2026, 10, 28, 15, 30, tzinfo=UTC)),
            [],
        )
        missing = [
            e
            for e in store.root[STATE_KEY]["outbox"].values()
            if e["phase"] == "missing"
        ]
        self.assertEqual(
            [(e["status"], e["dropped"]) for e in missing],
            [("expired", "workout_synced")],
        )

    def test_missing_question_expires_48h_after_due(self):
        due = datetime(2026, 10, 28, 3, 30, tzinfo=UTC)
        store = MemoryStore(self.state)
        api = FakeAPI()
        self.assertEqual(self.missing_tick(store, api, due + timedelta(hours=48)), [])
        self.assertFalse(store.root[STATE_KEY]["outbox"])
        # Queued in quiet hours, then no job runs until after the window: it is never sent.
        store = MemoryStore(self.state)
        api = FakeAPI()
        self.missing_tick(store, api, datetime(2026, 10, 28, 6, 15, tzinfo=UTC))
        self.assertEqual(
            self.missing_tick(store, api, due + timedelta(hours=48, minutes=5)), []
        )
        self.assertEqual(
            [e["status"] for e in store.root[STATE_KEY]["outbox"].values()], ["expired"]
        )

    def test_missing_question_suppressed_by_already_discovered_session(self):
        run = workout(start=datetime(2026, 10, 28, 0, 45, tzinfo=UTC))
        discover(self.state, [run], self.a, NOW)
        prompts(self.state, [], self.a, datetime(2026, 10, 28, 15, 30, tzinfo=UTC))
        self.assertFalse([k for k in self.state["outbox"] if k.startswith("missing:")])

    def test_queued_missing_question_dropped_after_week_rolls_over(self):
        store = MemoryStore(self.state)
        api = FakeAPI()
        self.missing_tick(store, api, datetime(2026, 10, 28, 6, 15, tzinfo=UTC))
        nxt = approval()
        nxt["approval_id"] = "week2"
        nxt["implementation_state"] = {
            "publication_receipt": {"approval_id": "week2", "schedule": []}
        }
        store.root["approved_coaching_weeks"]["2026-11-02"] = nxt
        store.root["current_approved_coaching_week"] = "2026-11-02"
        store.rows = [workout(start=datetime(2026, 10, 28, 0, 45, tzinfo=UTC))]
        self.assertEqual(
            self.missing_tick(store, api, datetime(2026, 10, 28, 15, 30, tzinfo=UTC)),
            [],
        )
        missing = [
            e
            for e in store.root[STATE_KEY]["outbox"].values()
            if e["phase"] == "missing"
        ]
        self.assertEqual([e["status"] for e in missing], ["expired"])

    def test_previous_week_last_session_still_asked_after_rollover(self):
        store = MemoryStore(self.state)
        api = FakeAPI()
        nxt = approval()
        nxt["approval_id"] = "week2"
        nxt["implementation_state"] = {
            "publication_receipt": {"approval_id": "week2", "schedule": []}
        }
        store.root["approved_coaching_weeks"]["2026-11-02"] = nxt
        store.root["current_approved_coaching_week"] = "2026-11-02"
        sent = self.missing_tick(store, api, datetime(2026, 10, 28, 15, 30, tzinfo=UTC))
        self.assertEqual(len(sent), 1)
        self.assertIn("Tuesday's Easy walk/jog", sent[0])

    # republishing the week makes a new approval_id; that alone must not re-ask.
    def republish(self, store, approval_id, **changes):
        a = approval()
        a["approval_id"] = approval_id
        receipt = a["implementation_state"]["publication_receipt"]
        receipt["approval_id"] = approval_id
        receipt["schedule"][0].update(changes)
        store.root["approved_coaching_weeks"]["2026-10-26"] = a

    def missing_questions(self, store, api, now):
        tick(store, api, now)
        return [
            e["content"]
            for e in api.sent
            if e.get("phase") == "missing" and e.get("proactive")
        ]

    def test_republished_week_does_not_reask_missing_question(self):
        for answered in (False, True):
            with self.subTest(answered=answered):
                store = MemoryStore(
                    new_state(NOW - timedelta(hours=3), "alex", "channel", "1")
                )
                api = FakeAPI()
                morning = datetime(2026, 10, 28, 15, 30, tzinfo=UTC)  # 08:30 Pacific
                first = self.missing_questions(store, api, morning)
                self.assertEqual(len(first), 1)
                if answered:
                    question = next(
                        e
                        for e in store.root[STATE_KEY]["outbox"].values()
                        if e["phase"] == "missing" and e.get("proactive")
                    )
                    api.history.append(
                        self.message(
                            mid="900",
                            parent=question["message_id"],
                            text="Moved it to tomorrow",
                        )
                    )
                # Same date and kind; a new time and title don't make it a new session.
                self.republish(
                    store,
                    "week1-v2",
                    start="18:00:00-07:00",
                    end="18:30:00-07:00",
                    title="Walk/jog",
                )
                self.assertEqual(
                    self.missing_questions(store, api, morning + timedelta(hours=2)),
                    first,
                )
                self.republish(store, "week1-v3")
                self.assertEqual(
                    self.missing_questions(store, api, morning + timedelta(hours=4)),
                    first,
                )
                missing = [
                    e
                    for e in store.root[STATE_KEY]["outbox"].values()
                    if e["phase"] == "missing" and e.get("proactive")
                ]
                self.assertEqual(len(missing), 1)
                if answered:
                    self.assertEqual(
                        [
                            f["phase"]
                            for s in store.root[STATE_KEY]["sessions"].values()
                            for f in s["feedback"]
                        ],
                        ["missing"],
                    )

    def test_republished_session_with_new_date_or_kind_can_still_be_asked(self):
        morning = datetime(2026, 10, 28, 15, 30, tzinfo=UTC)
        cases = {
            # Moved to Wednesday: due 20:30 Pacific Oct 28, asked the next morning.
            "date": (
                dict(date="2026-10-28"),
                datetime(2026, 10, 29, 15, 30, tzinfo=UTC),
                "Wednesday's Easy walk/jog",
            ),
            # Same Tuesday slot, now a lift.
            "kind": (
                dict(kind="lift", title="Upper body"),
                morning + timedelta(hours=2),
                "Tuesday's Upper body",
            ),
        }
        for name, (changes, when, title) in cases.items():
            with self.subTest(changed=name):
                store = MemoryStore(
                    new_state(NOW - timedelta(hours=3), "alex", "channel", "1")
                )
                api = FakeAPI()
                first = self.missing_questions(store, api, morning)
                self.assertEqual(len(first), 1)
                self.republish(store, "week1-v2", **changes)
                second = self.missing_questions(store, api, when)
                self.assertEqual(len(second), 2)
                self.assertIn(title, second[1])

    # a question waiting overnight is dropped if the republished week no longer plans it.
    def test_queued_missing_question_dropped_when_republish_removes_session(self):
        republished = {
            "removed": lambda a: a["implementation_state"]["publication_receipt"][
                "schedule"
            ].pop(0),
            "moved": lambda a: a["implementation_state"]["publication_receipt"][
                "schedule"
            ][0].update(date="2026-10-29"),
            "now a lift": lambda a: a["implementation_state"]["publication_receipt"][
                "schedule"
            ][0].update(kind="lift", title="Upper body"),
        }
        for name, change in republished.items():
            with self.subTest(republish=name):
                store = MemoryStore(
                    new_state(NOW - timedelta(hours=3), "alex", "channel", "1")
                )
                api = FakeAPI()
                after_ten = datetime(2026, 10, 28, 6, 15, tzinfo=UTC)  # 23:15 Pacific
                self.assertEqual(self.missing_questions(store, api, after_ten), [])
                self.republish(store, "week1-v2")
                change(store.root["approved_coaching_weeks"]["2026-10-26"])
                morning = datetime(2026, 10, 28, 15, 30, tzinfo=UTC)  # 08:30 Pacific
                sent = self.missing_questions(store, api, morning)
                # The new Tuesday lift is a different session and may still be asked about.
                self.assertFalse([q for q in sent if "walk/jog" in q])
                walk_jog = [
                    e
                    for e in store.root[STATE_KEY]["outbox"].values()
                    if e["phase"] == "missing" and "walk/jog" in e["content"]
                ]
                self.assertEqual(
                    [(e["status"], e.get("dropped")) for e in walk_jog],
                    [("expired", "no_longer_planned")],
                )

    def test_queued_missing_question_kept_while_previous_week_plans_it(self):
        store = MemoryStore(self.state)
        api = FakeAPI()
        self.missing_questions(store, api, datetime(2026, 10, 28, 6, 15, tzinfo=UTC))
        nxt = approval()
        nxt["approval_id"] = "week2"
        nxt["implementation_state"] = {
            "publication_receipt": {"approval_id": "week2", "schedule": []}
        }
        store.root["approved_coaching_weeks"]["2026-11-02"] = nxt
        store.root["current_approved_coaching_week"] = "2026-11-02"
        sent = self.missing_questions(
            store, api, datetime(2026, 10, 28, 15, 30, tzinfo=UTC)
        )
        self.assertEqual(len(sent), 1)

    def test_queued_missing_question_kept_without_a_published_receipt(self):
        store = MemoryStore(self.state)
        api = FakeAPI()
        self.missing_questions(store, api, datetime(2026, 10, 28, 6, 15, tzinfo=UTC))
        del store.root["approved_coaching_weeks"]["2026-10-26"]["implementation_state"][
            "publication_receipt"
        ]
        # A valid previous week alone doesn't clear the current week's questions.
        earlier = approval()
        earlier["approval_id"] = "week0"
        earlier["implementation_state"] = {
            "publication_receipt": {"approval_id": "week0", "schedule": []}
        }
        store.root["approved_coaching_weeks"]["2026-10-19"] = earlier
        sent = self.missing_questions(
            store, api, datetime(2026, 10, 28, 15, 30, tzinfo=UTC)
        )
        self.assertEqual(len(sent), 1)

    def test_missing_question_does_not_repeat_weekday_in_title(self):
        self.a["implementation_state"]["publication_receipt"]["schedule"][0][
            "title"
        ] = "Tuesday walk/jog"
        prompts(self.state, [], self.a, NOW + timedelta(hours=2, minutes=1))
        self.assertIn(
            "workout for Tuesday walk/jog.",
            next(iter(self.state["outbox"].values()))["content"],
        )

    def test_missing_question_queued_before_b39_keeps_same_day_rule(self):
        late = NOW + timedelta(hours=2, minutes=1)
        prompts(self.state, [], self.a, late)
        event = next(iter(self.state["outbox"].values()))
        event.pop("expires_at")
        store = MemoryStore(self.state)
        api = FakeAPI()
        prompts(self.state, [], self.a, datetime(2026, 10, 28, 15, 30, tzinfo=UTC))
        self.assertNotIn("expires_at", event)
        deliver(
            self.state,
            api,
            store,
            datetime(2026, 10, 28, 15, 30, tzinfo=UTC),
            "America/Los_Angeles",
        )
        self.assertEqual((api.sent, event["status"]), ([], "expired"))

    def test_walk_review_and_optional_run_do_not_get_missing_run_prompts(self):
        late = NOW + timedelta(hours=2, minutes=1)
        for kind in ("walk", "review", "mobility", "hike", "travel", "recovery", "run"):
            with self.subTest(kind=kind):
                a = approval()
                day = a["implementation_state"]["publication_receipt"]["schedule"][0]
                day["kind"] = kind
                if kind == "run":
                    day["track_completion"] = False
                fresh = new_state(NOW - timedelta(hours=3), "alex", "channel", "1")
                prompts(fresh, [], a, late)
                self.assertFalse(fresh["outbox"])

    def test_explicit_lift_kind_does_not_require_hevy_routine_id(self):
        a = approval()
        a["implementation_state"]["publication_receipt"]["schedule"][0]["kind"] = "lift"
        late = NOW + timedelta(hours=2, minutes=1)
        prompts(self.state, [workout(category="Strength Training")], a, late)
        self.assertFalse(self.state["outbox"])

    def test_missing_suppressed_even_when_lift_in_grace_period(self):
        a = approval()
        a["implementation_state"]["publication_receipt"]["schedule"][0]["routine"] = (
            "hevy"
        )
        late = NOW + timedelta(hours=2, minutes=1)
        prompts(self.state, [workout(category="Strength Training")], a, late)
        self.assertFalse(self.state["outbox"])

    def test_outbox_claim_before_send_and_repeat_skips(self):
        self.build()
        api = FakeAPI()
        store = MemoryStore(self.state)
        api.store = store
        self.assertEqual(
            deliver(self.state, api, store, NOW, "America/Los_Angeles")["sent"], 1
        )
        self.assertEqual(
            deliver(self.state, api, store, NOW, "America/Los_Angeles")["sent"], 0
        )

    def test_accepted_but_timeout_recovers_without_duplicate(self):
        self.build()
        api = FakeAPI()
        api.accept_then_fail = True
        store = MemoryStore(self.state)
        with self.assertRaises(TimeoutError):
            deliver(self.state, api, store, NOW, "America/Los_Angeles")
        self.assertEqual(
            deliver(self.state, api, store, NOW, "America/Los_Angeles")["uncertain"], 0
        )
        self.assertEqual(len(api.sent), 1)
        self.assertEqual(next(iter(self.state["outbox"].values()))["status"], "sent")

    def test_reply_to_lost_receipt_is_not_skipped(self):
        self.build()
        api = FakeAPI()
        api.accept_then_fail = True
        store = MemoryStore(self.state, [self.row])
        with self.assertRaises(TimeoutError):
            deliver(self.state, api, store, NOW, "America/Los_Angeles")
        api.accept_then_fail = False
        api.history.append(self.message(mid="101", parent="100"))
        tick(store, api, NOW)
        saved = store.load()[STATE_KEY]
        self.assertIn("101", saved["processed_replies"])

    def test_unknown_send_not_blindly_retried(self):
        self.build()
        api = FakeAPI()
        api.fail = True
        store = MemoryStore(self.state)
        with self.assertRaises(TimeoutError):
            deliver(self.state, api, store, NOW, "America/Los_Angeles")
        api.fail = False
        self.assertEqual(
            deliver(self.state, api, store, NOW, "America/Los_Angeles")["uncertain"], 1
        )
        self.assertEqual(len(api.sent), 0)

    def test_dry_run_has_no_writes_or_sends(self):
        store = MemoryStore(self.state, [self.row])
        api = FakeAPI()
        self.assertEqual(tick(store, api, NOW, True)["status"], "dry_run")
        self.assertFalse(store.saves)
        self.assertFalse(api.sent)

    def test_scoping_mismatch_fails_closed(self):
        self.state["user_id"] = "other"
        with self.assertRaisesRegex(ValueError, "scope_mismatch"):
            tick(MemoryStore(self.state), FakeAPI(), NOW)

    def test_expired_checkin_not_delivered_after_outage(self):
        self.build()
        api = FakeAPI()
        store = MemoryStore(self.state)
        deliver(self.state, api, store, NOW + timedelta(days=3), "America/Los_Angeles")
        self.assertFalse(api.sent)

    def test_discord_payload_cannot_mass_mention(self):
        api = DiscordAPI("test", "channel", "alex")
        api.request = Mock(return_value={"id": "1"})
        api.send({"content": "@everyone", "nonce": "n", "reply_to": "10"})
        payload = api.request.call_args.kwargs["json"]
        self.assertEqual(payload["allowed_mentions"]["parse"], [])
        self.assertTrue(payload["enforce_nonce"])


if __name__ == "__main__":
    unittest.main()
