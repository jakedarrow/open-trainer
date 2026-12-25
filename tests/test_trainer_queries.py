import copy
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import unittest

from trainer.trainer_metrics import (
    compact_feedback,
    concern_context,
    digest,
    group_workouts,
    step_progress,
)
from trainer.trainer_queries import TrainerQueries

NOW = datetime(2026, 10, 28, 2, tzinfo=timezone.utc)  # Oct 27 in Los Angeles


class Cursor:
    def __init__(self, responses):
        self.responses = iter(responses)
        self.calls = []

    def execute(self, sql, params=None):
        self.calls.append((sql, params))
        self.result = next(self.responses)

    def fetchone(self):
        return self.result

    def fetchall(self):
        return self.result

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass


class FakeDB:
    def __init__(self, responses):
        self.c = Cursor(responses)

    @contextmanager
    def get_connection(self):
        yield self

    def cursor(self, **kwargs):
        return self.c


def workout(source, identity, offset=0):
    return dict(
        source=source,
        external_id=identity,
        workout_type="strength",
        start_time=NOW - timedelta(hours=2) + timedelta(minutes=offset),
        end_time=NOW - timedelta(hours=1) + timedelta(minutes=offset),
    )


class MetricsTests(unittest.TestCase):
    def test_repeated_concerns_group_without_losing_history_or_claiming_resolution(
        self,
    ):
        rows = [
            dict(
                id=f"intake-{i}",
                canonical_region="shoulder_glenohumeral",
                side="right",
                category="pain",
                raw_text="Right shoulder pinch on flat barbell bench",
                source="intake_form",
                status="active",
                severity="mild",
                first_reported_date="2026-10-03",
                last_mentioned_date="2026-10-03",
            )
            for i in range(4)
        ]
        before = copy.deepcopy(rows)
        result = concern_context(rows)
        self.assertEqual(len(result["reported_concerns"]), 1)
        group = result["reported_concerns"][0]
        self.assertEqual(group["record_count"], 4)
        self.assertEqual(
            {s["id"] for s in group["source_records"]}, {r["id"] for r in rows}
        )
        self.assertEqual(group["current_symptoms"], "not_established_by_record")
        self.assertEqual(rows, before)

    def test_title_only_flag_is_unconfirmed_and_distinct_reports_stay_distinct(self):
        rows = [
            dict(
                id="title",
                canonical_region="knee_patellofemoral",
                side="bilateral",
                category="pain",
                raw_text="Upper Pull & Marathon Knee Armor",
                source="hevy_notes",
            ),
            dict(
                id="chat",
                canonical_region="knee_patellofemoral",
                side="left",
                category="pain",
                raw_text="Knee hurt on stairs",
                source="chat",
            ),
            dict(
                id="chat2",
                canonical_region="knee_patellofemoral",
                side="left",
                category="pain",
                raw_text="Knee hurt during running",
                source="chat",
            ),
        ]
        result = concern_context(rows)
        self.assertEqual(result["unconfirmed_source_notes"][0]["id"], "title")
        self.assertEqual(len(result["reported_concerns"]), 2)

    def test_closed_local_days_null_is_missing_zero_is_valid(self):
        rows = [
            {"date": "2026-10-25", "step_count": 0},
            {"date": "2026-10-26", "step_count": Decimal(10000)},
            {"date": "2026-10-24", "step_count": None},
            {"date": "2026-10-27", "step_count": 90000},
        ]
        result = step_progress(rows, NOW, "America/Los_Angeles", 10000, 3)
        self.assertEqual(result["average_steps"], 5000)
        self.assertEqual(result["recorded_days"], 2)
        self.assertEqual(result["missing_dates"], ["2026-10-24"])
        self.assertEqual(result["days_at_long_term_goal"], 1)

    def test_absence_is_unknown_not_zero(self):
        result = step_progress([], NOW, "America/Los_Angeles")
        self.assertIsNone(result["average_steps"])
        self.assertIsNone(result["days_at_long_term_goal"])

    def test_aliases_keep_hevy_sets_without_counting_health_copy(self):
        rows = [workout("apple_health", "watch", 2), workout("hevy", "lift")]
        sets = [dict(source="hevy", workout_external_id="lift", reps=15)]
        before = copy.deepcopy(rows)
        result = group_workouts(rows, sets)
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["evidence_ref"], "workout:hevy:lift")
        self.assertEqual(len(result[0]["sources"]), 2)
        self.assertEqual(result[0]["sets"], sets)
        self.assertEqual(rows, before)

    def test_same_source_sessions_are_not_collapsed(self):
        self.assertEqual(
            len(group_workouts([workout("hevy", "a"), workout("hevy", "b")], [])), 2
        )

    def test_older_unresolved_feedback_is_retained(self):
        state = {
            "sessions": {
                "old": {
                    "local_day": "2026-10-01",
                    "end_time": "2026-10-01T20:00:00+00:00",
                    "review_status": "ready_for_coach_review",
                    "feedback": [{"text": "dips hurt"}],
                }
            },
            "outbox": {},
        }
        result = compact_feedback(state, NOW - timedelta(days=3), NOW)
        self.assertEqual(result[0]["responses"][0]["text"], "dips hurt")
        self.assertEqual(result[0]["evidence_ref"], "feedback:old")


class QueryTests(unittest.TestCase):
    def test_symptoms_show_latest_exact_feedback_alongside_historical_concerns(self):
        rows = [
            dict(
                id="old",
                source="chat",
                canonical_region="elbow_joint",
                side="left",
                category="pain",
                raw_text="Mild ache yesterday",
                status="active",
            )
        ]
        state = {
            "sessions": {
                "run": {
                    "end_time": (NOW - timedelta(hours=1)).isoformat(),
                    "local_day": "2026-10-27",
                    "kind": "run",
                    "feedback": [
                        {
                            "text": "Elbow zero out of ten",
                            "phase": "morning",
                            "message_id": "reply",
                        }
                    ],
                }
            }
        }
        db = FakeDB(
            [None, {"home_tz": "UTC"}, rows, {"value": {}}, {"value": state}, []]
        )
        result = TrainerQueries(db, "alex").query("symptoms", now=NOW)
        self.assertEqual(
            result["data"]["untracked_signals"]["reported_concerns"][0]["status"],
            "active",
        )
        self.assertEqual(
            result["data"]["recent_self_reports"][0]["responses"][0]["text"],
            "Elbow zero out of ten",
        )
        self.assertIn("concern:old", result["receipt"]["record_refs"])
        self.assertIn("feedback:run", result["receipt"]["record_refs"])
        self.assertTrue(
            all(
                sql.lstrip().startswith(("SELECT", "SET TRANSACTION"))
                for sql, _ in db.c.calls
            )
        )

    def test_symptoms_moves_rows_cleared_by_phase_record_aside(self):
        rows = [
            dict(
                id="intake-1",
                source="intake_form",
                canonical_region="shoulder_glenohumeral",
                side="right",
                category="pain",
                raw_text="Pinch on flat bench",
                status="active",
            ),
            dict(
                id="chat-2",
                source="chat",
                canonical_region="elbow_joint",
                side="left",
                category="pain",
                raw_text="Elbow ache",
                status="active",
            ),
        ]
        phases = {
            "records": {
                "right_shoulder": dict(
                    concern_id="right_shoulder",
                    label="Right shoulder",
                    phase="cleared",
                    phase_since="2026-10-27",
                    signal_ids=["intake-1"],
                    cleared_on="2026-10-27",
                    clearance_basis="user_attested",
                )
            }
        }
        db = FakeDB(
            [None, {"home_tz": "UTC"}, rows, {"value": phases}, {"value": {}}, []]
        )
        data = TrainerQueries(db, "alex").query("symptoms", now=NOW)["data"]
        self.assertEqual(
            [c["raw_text"] for c in data["untracked_signals"]["reported_concerns"]],
            ["Elbow ache"],
        )
        self.assertEqual(
            data["cleared_concerns"][0]["clearance_basis"], "user_attested"
        )

    def test_symptoms_active_list_is_the_tracker_and_signal_rows_are_proposals(self):
        """a tracked concern with no injury_signal row is active; signal rows a
        record covers (open or cleared) leave the proposal list."""
        rows = [
            dict(
                id="intake-1",
                source="intake_form",
                canonical_region="shoulder_glenohumeral",
                side="right",
                category="pain",
                raw_text="Pinch",
                status="active",
            ),
            dict(
                id="hevy-knee",
                source="hevy_notes",
                canonical_region="knee_patellofemoral",
                side="bilateral",
                category="injury",
                raw_text="Knee Armor",
                status="active",
            ),
        ]
        phases = {
            "records": {
                "right_elbow": dict(
                    concern_id="right_elbow",
                    label="Right elbow",
                    region="elbow_joint",
                    side="right",
                    phase="protect",
                    phase_since="2026-10-27",
                    signal_ids=["feedback:abc"],
                    pain_limit=3,
                ),
                "right_shoulder": dict(
                    concern_id="right_shoulder",
                    label="Right shoulder",
                    region="shoulder_glenohumeral",
                    side="right",
                    phase="cleared",
                    phase_since="2026-10-27",
                    signal_ids=["intake-1"],
                    cleared_on="2026-10-27",
                    clearance_basis="user_attested",
                ),
            }
        }
        db = FakeDB(
            [None, {"home_tz": "UTC"}, rows, {"value": phases}, {"value": {}}, []]
        )
        result = TrainerQueries(db, "alex").query("symptoms", now=NOW)
        data = result["data"]
        self.assertEqual(
            [c["concern_id"] for c in data["active_concerns"]], ["right_elbow"]
        )
        self.assertEqual(data["active_concerns"][0]["phase"], "protect")
        self.assertEqual(data["untracked_signals"]["reported_concerns"], [])
        self.assertEqual(
            [n["id"] for n in data["untracked_signals"]["unconfirmed_source_notes"]],
            ["hevy-knee"],
        )
        self.assertNotIn("active_concerns", data["untracked_signals"])
        self.assertIn("injury_phase:right_elbow", result["receipt"]["record_refs"])
        self.assertNotIn("concern:intake-1", result["receipt"]["record_refs"])

    def test_goals_load_canonical_macrocycle_without_advancing_or_using_history(self):
        macro = {
            "plan_id": "marathon-plan",
            "revision": 2,
            "status": "draft",
            "current_block_id": "return_to_consistency",
            "review_dates": ["2026-10-01"],
            "target_event": {"date": "2026-11-29", "status": "provisional"},
        }
        state = {
            "version": 1,
            "daily_steps": {"target_steps": 10000},
            "macrocycle_plan": macro,
            "legacy_report": {"current_block_id": "race_ready"},
        }
        before = copy.deepcopy(state)
        db = FakeDB([None, {"home_tz": "UTC"}, {"value": state}, []])
        result = TrainerQueries(db, "alex").query("goals", now=NOW)
        self.assertEqual(result["data"]["macrocycle_plan"], macro)
        self.assertNotIn("legacy_report", result["data"])
        self.assertIn("goal:macrocycle_plan", result["receipt"]["record_refs"])
        self.assertIn("goal:daily_steps", result["receipt"]["record_refs"])
        self.assertEqual(state, before)
        self.assertTrue(
            all(
                sql.lstrip().startswith(("SELECT", "SET TRANSACTION"))
                for sql, _ in db.c.calls
            )
        )

    def test_goals_exposes_reported_rings_and_preferences_without_inventing_completion(
        self,
    ):
        rings = {
            "source": "self_report",
            "move_kcal": 400,
            "exercise_minutes": 20,
            "stand_hours": 6,
        }
        preferences = {"recovery_day": {"prefer_easy_movement_when_appropriate": True}}
        state = {
            "version": 1,
            "activity_rings": rings,
            "coaching_preferences": preferences,
            "unrelated_private_state": "omit",
        }
        before = copy.deepcopy(state)
        db = FakeDB([None, {"home_tz": "UTC"}, {"value": state}, []])
        result = TrainerQueries(db, "alex").query("goals", now=NOW)
        self.assertEqual(result["data"]["activity_rings"], rings)
        self.assertEqual(result["data"]["coaching_preferences"], preferences)
        self.assertNotIn("unrelated_private_state", result["data"])
        self.assertNotIn("completion", result["data"]["activity_rings"])
        self.assertIn("goal:activity_rings", result["receipt"]["record_refs"])
        self.assertIn("goal:coaching_preferences", result["receipt"]["record_refs"])
        self.assertEqual(state, before)
        self.assertTrue(
            all(
                sql.lstrip().startswith(("SELECT", "SET TRANSACTION"))
                for sql, _ in db.c.calls
            )
        )

    def test_rings_uses_latest_receipt_scoped_to_athlete_and_marks_partial_day(self):
        from trainer.activity_rings import RING_COLUMNS

        upload = {
            "batch_id": "batch-test",
            "generated_at": NOW,
            "completed_at": NOW,
            "metrics_csv": "date,"
            + ",".join(RING_COLUMNS)
            + "\n2026-10-27,420,400,25,20,7,6,0\n",
        }
        db = FakeDB([None, {"home_tz": "America/Los_Angeles"}, upload, []])
        result = TrainerQueries(db, "alex").query("rings", now=NOW, days=1)
        self.assertEqual(result["data"]["status"], "available")
        self.assertTrue(result["data"]["daily_records"][0]["is_partial_today"])
        self.assertEqual(db.c.calls[2][1], ("alex", NOW))
        self.assertIn("health_upload:batch-test", result["receipt"]["record_refs"])
        self.assertTrue(
            all(
                sql.lstrip().startswith(("SELECT", "SET TRANSACTION"))
                for sql, _ in db.c.calls
            )
        )

    def test_plan_exposes_pending_publication_without_replacing_active_approval(self):
        pending = {
            "status": "partial",
            "manifest": {"program_id": "next", "revision": 1, "sessions": [{}, {}]},
            "receipts": {"first": {"state": "verified"}},
            "staged_at": NOW.isoformat(),
        }
        active = {
            "status": "approved",
            "approval_id": "previous",
            "plan": {"target_start": "2026-10-26"},
        }
        db = FakeDB(
            [None, {"home_tz": "UTC"}, {"approval": active, "pending": pending}, []]
        )
        r = TrainerQueries(db, "alex").query("plan", now=NOW)
        self.assertEqual(r["data"]["approved_program"]["approval_id"], "previous")
        self.assertEqual(r["data"]["pending_publication"]["verified_count"], 1)
        self.assertEqual(r["data"]["pending_publication"]["session_count"], 2)
        db = FakeDB(
            [None, {"home_tz": "UTC"}, {"approval": active, "pending": None}, []]
        )
        self.assertIsNone(
            TrainerQueries(db, "alex").query("plan", now=NOW)["data"][
                "pending_publication"
            ]
        )

    def test_plan_reports_strategy_mismatch_without_rewriting_source(self):
        macro = dict(plan_id="plan", revision=2, current_block_id="travel")
        active = dict(
            status="approved",
            approval_id="old",
            source_macrocycle=dict(plan_id="plan", revision=1, block_id="base"),
        )
        db = FakeDB(
            [
                None,
                {"home_tz": "UTC"},
                {"approval": active, "pending": None, "macrocycle": macro},
                [],
            ]
        )
        result = TrainerQueries(db, "alex").query("plan", now=NOW)
        self.assertEqual(
            result["data"]["strategy_consistency"]["status"], "review_required"
        )
        self.assertEqual(
            result["data"]["approved_program"]["source_macrocycle"]["revision"], 1
        )
        self.assertIn("goal:macrocycle_plan", result["receipt"]["record_refs"])
        self.assertTrue(
            all(
                sql.lstrip().startswith(("SELECT", "SET TRANSACTION"))
                for sql, _ in db.c.calls
            )
        )

    def test_steps_scoped_readonly_and_receipt_matches_content(self):
        db = FakeDB(
            [
                None,
                {"home_tz": "America/Los_Angeles"},
                [{"date": "2026-10-26", "step_count": 10000}],
                {
                    "value": {
                        "daily_steps": {"status": "active_goal", "target_steps": 10000}
                    }
                },
                [],
            ]
        )
        result = TrainerQueries(db, "alex").query("steps", now=NOW, days=7)
        self.assertIn("REPEATABLE READ READ ONLY", db.c.calls[0][0])
        self.assertTrue(
            all(
                sql.lstrip().startswith(("SELECT", "SET TRANSACTION"))
                for sql, _ in db.c.calls
            )
        )
        self.assertEqual(db.c.calls[2][1][0], "alex")
        self.assertEqual(result["data"]["days_at_long_term_goal"], 1)
        self.assertEqual(result["window"]["end_exclusive"], "2026-10-27")
        content = {k: v for k, v in result.items() if k not in ("query_id", "receipt")}
        self.assertEqual(result["receipt"]["result_hash"], digest(content))

    def test_exact_exercise_name_is_parameterized_and_athlete_scoped(self):
        db = FakeDB([None, {"home_tz": "UTC"}, [], []])
        name = "Bench Press (Barbell)' OR true --"
        result = TrainerQueries(db, "alex").query("exercise", name=name, now=NOW)
        sql, params = db.c.calls[2]
        self.assertNotIn(name, sql)
        self.assertEqual(
            params,
            (
                "alex",
                NOW.replace(hour=0) - timedelta(days=14),
                NOW,
                name,
                20,
                "alex",
                name,
            ),
        )
        self.assertEqual(result["data"]["sets"], [])

    def test_missing_athlete_has_no_fallback(self):
        with self.assertRaisesRegex(ValueError, "unknown_athlete"):
            TrainerQueries(FakeDB([None, None]), "alex").query("plan", now=NOW)

    def test_invalid_inputs_fail_before_connection(self):
        for args in (
            {"resource": "oops"},
            {"resource": "steps", "days": 0},
            {"resource": "exercise", "name": ""},
            {"resource": "workouts", "limit": True},
            {"resource": "steps", "now": datetime(2026, 10, 28)},  # noqa: DTZ001 - naive on purpose: the test checks naive input
        ):
            with self.subTest(args=args), self.assertRaises(ValueError):
                TrainerQueries(None, "alex").query(**args)

    def test_workout_limit_marks_coverage(self):
        db = FakeDB(
            [
                None,
                {"home_tz": "UTC"},
                [workout("hevy", "a"), workout("hevy", "b")],
                [],
                [],
            ]
        )
        result = TrainerQueries(db, "alex").query("workouts", limit=1, now=NOW)
        self.assertTrue(result["coverage"]["truncated"])
        self.assertEqual(len(result["data"]["sessions"]), 1)


if __name__ == "__main__":
    unittest.main()
