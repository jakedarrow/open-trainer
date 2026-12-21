import copy
from datetime import datetime, timezone
import unittest

from trainer import exercise_library
from trainer.exercise_selection import (
    TrainingEnvironmentError,
    check_planned,
    shortlist,
    validate_environment,
)
from trainer.training_environment import revise, validate
from trainer.training_strategy import digest
from tests.test_trainer_queries import FakeDB
from trainer.trainer_queries import TrainerQueries

NOW = datetime(2026, 11, 24, 20, tzinfo=timezone.utc)
LIB = exercise_library.load()


def environment():
    return {
        "default_location": "gym",
        "locations": {
            "gym": {
                "label": "Main gym",
                "equipment": ["barbell", "dumbbell", "cable", "bench"],
                "specific_equipment": [
                    "ex_iso_lateral_chest_press",
                    "ex_chest_fly_machine",
                ],
            },
            "hotel": {"label": "Hotel", "equipment": ["dumbbell", "bench"]},
        },
        "constraints": [
            {
                "id": "right_shoulder_flat_bb_bench",
                "action": "exclude",
                "match": {"exercise_ids": ["ex_bench_press"]},
                "reason": "Right shoulder pinch on flat barbell bench",
                "source": "test",
            },
            {
                "id": "no_valsalva",
                "action": "caution",
                "match": {"valsalva_risk": ["high"]},
                "reason": "Avoid heavy breath-holding",
                "cue": "Exhale through the concentric",
                "source": "test",
            },
        ],
    }


def names(cards):
    return [c["exercise_id"] for c in cards]


class SelectorTests(unittest.TestCase):
    def test_exclusions_and_missing_gear_are_explained_not_dropped(self):
        result = shortlist(LIB, environment(), patterns=("horizontal_push",))
        self.assertIn("ex_db_bench_press", names(result["eligible"]))
        self.assertIn("ex_iso_lateral_chest_press", names(result["eligible"]))
        excluded = {c["exercise_id"]: c for c in result["excluded"]}
        self.assertEqual(
            excluded["ex_bench_press"]["constraint_ids"],
            ["right_shoulder_flat_bb_bench"],
        )
        self.assertIn("not listed", excluded["ex_chest_press_machine"]["reasons"][0])

    def test_cardio_is_eligible_like_any_exercise(self):
        result = shortlist(LIB, environment(), modality="conditioning")
        self.assertIn("ex_walking", names(result["eligible"]))

    def test_caution_keeps_exercise_eligible_with_cue(self):
        result = shortlist(LIB, environment(), patterns=("hip_hinge",))
        rdl = next(
            c
            for c in result["eligible"]
            if c["exercise_id"] == "ex_romanian_deadlift_bb"
        )
        self.assertEqual(rdl["cautions"][0]["constraint_id"], "no_valsalva")
        self.assertEqual(rdl["cautions"][0]["cue"], "Exhale through the concentric")

    def test_recent_movements_listed_first(self):
        result = shortlist(
            LIB,
            environment(),
            patterns=("horizontal_push",),
            recent={"ex_iso_lateral_chest_press": 3},
        )
        self.assertEqual(
            result["eligible"][0]["exercise_id"], "ex_iso_lateral_chest_press"
        )

    def test_location_changes_available_gear(self):
        result = shortlist(
            LIB, environment(), patterns=("horizontal_pull",), location="hotel"
        )
        self.assertIn("ex_chest_supported_row_db", names(result["eligible"]))
        self.assertNotIn("ex_seated_cable_row", names(result["eligible"]))
        with self.assertRaises(TrainingEnvironmentError):
            shortlist(
                LIB, environment(), patterns=("horizontal_pull",), location="moon"
            )

    def test_muscle_slot_filter(self):
        result = shortlist(
            LIB,
            environment(),
            muscles=("triceps",),
            patterns=("elbow_extension_isolation",),
        )
        self.assertTrue(result["eligible"])
        self.assertTrue(
            all("triceps" in c["primary_muscles"] for c in result["eligible"])
        )

    def test_planned_check_flags_unknown_unavailable_and_excluded(self):
        sessions = [
            {
                "id": "push",
                "location": "hotel",
                "exercises": [
                    {"exercise_title": "Bench Press (Barbell)"},
                    {"exercise_title": "Mystery Press"},
                    {"exercise_title": "Bench Press (Dumbbell)"},
                ],
            }
        ]
        result = check_planned(LIB, environment(), sessions)
        issues = {(f["exercise_title"], f["issue"]) for f in result["findings"]}
        self.assertEqual(result["status"], "review_required")
        self.assertIn(("Bench Press (Barbell)", "excluded_by_constraint"), issues)
        self.assertIn(("Bench Press (Barbell)", "equipment_unavailable"), issues)
        self.assertIn(("Mystery Press", "not_in_library"), issues)
        self.assertFalse(any(t == "Bench Press (Dumbbell)" for t, _ in issues))

    def test_plan_can_introduce_a_new_lift_by_proposing_its_entry(self):
        sessions = [
            {"id": "legs", "exercises": [{"exercise_title": "Hack Squat (Machine)"}]}
        ]
        self.assertEqual(
            check_planned(LIB, environment(), sessions)["status"], "review_required"
        )
        entry = copy.deepcopy(LIB["ex_pendulum_squat"])
        entry.update(hevy_name="Hack Squat (Machine)", aliases=[])
        result = check_planned(LIB, environment(), sessions, {"ex_hack_squat": entry})
        issues = [f["issue"] for f in result["findings"]]
        self.assertIn("new_library_entry", issues)
        self.assertIn(
            "equipment_unavailable", issues
        )  # still gear-checked: not listed at the gym
        env = environment()
        env["locations"]["gym"]["specific_equipment"].append("ex_hack_squat")
        with self.assertRaises(TrainingEnvironmentError):
            validate_environment(env, LIB)  # unknown until added to the library
        bad = dict(entry, modality="nonsense")
        self.assertIn(
            "invalid_proposed_entry",
            [
                f["issue"]
                for f in check_planned(
                    LIB, environment(), sessions, {"ex_hack_squat": bad}
                )["findings"]
            ],
        )

    def test_environment_validation(self):
        validate_environment(environment(), LIB)
        bad = environment()
        bad["constraints"][0]["match"] = {"exercise_ids": ["ex_nope"]}
        with self.assertRaises(TrainingEnvironmentError):
            validate_environment(bad, LIB)
        bad = environment()
        bad["constraints"][0]["reason"] = ""
        with self.assertRaises(TrainingEnvironmentError):
            validate_environment(bad, LIB)
        bad = environment()
        bad["default_location"] = "home"
        with self.assertRaises(TrainingEnvironmentError):
            validate_environment(bad, LIB)


def request(env, expected):
    return {
        "version": 1,
        "athlete_id": "test",
        "approval_source": "Chat: yes",
        "reason": "Record gear",
        "expected_hash": expected,
        "environment": env,
    }


class EnvironmentRecordTests(unittest.TestCase):
    def test_first_record_then_revision_keeps_history_and_unrelated_state(self):
        state = {"athlete_goals_v1": {"daily_steps": {"keep": True}}, "other": 1}
        before = copy.deepcopy(state)
        updated, result = revise(
            state, validate(request(environment(), None), "test", LIB), NOW
        )
        self.assertEqual(state, before)
        self.assertEqual(result["revision"], 1)
        self.assertEqual(updated["athlete_goals_v1"]["daily_steps"], {"keep": True})
        record = updated["athlete_goals_v1"]["training_environment"]
        self.assertEqual(record["approval_source"], "Chat: yes")

        env2 = copy.deepcopy(record)
        env2["locations"]["gym"]["equipment"].append("sled")
        r2 = validate(request(env2, digest(record)), "test", LIB)
        self.assertNotIn("revision", r2["environment"])
        again, result2 = revise(updated, r2, NOW)
        self.assertEqual(result2["revision"], 2)
        self.assertEqual(again["training_environment_history_v1"]["1"], record)
        self.assertEqual(revise(again, r2, NOW)[1]["status"], "already_applied")

    def test_stale_basis_and_missing_provenance_rejected(self):
        state = {"athlete_goals_v1": {}}
        updated, _ = revise(
            state, validate(request(environment(), None), "test", LIB), NOW
        )
        with self.assertRaises(TrainingEnvironmentError):
            revise(
                updated,
                validate(
                    request(environment() | {"constraints": []}, None), "test", LIB
                ),
                NOW,
            )
        with self.assertRaises(TrainingEnvironmentError):
            validate(
                dict(request(environment(), None), approval_source=""), "test", LIB
            )


class OptionsQueryTests(unittest.TestCase):
    def test_options_reads_environment_and_recent_lifts_readonly(self):
        goals = {"training_environment": dict(environment(), revision=4)}
        lifts = [
            {"exercise_title": "Iso-Lateral Chest Press (Machine)", "sessions": 2},
            {"exercise_title": "Custom Thing", "sessions": 1},
        ]
        db = FakeDB(
            [None, {"home_tz": "UTC"}, {"value": goals}, {"value": {}}, lifts, []]
        )
        result = TrainerQueries(db, "alex").query(
            "options", patterns=["horizontal_push"], days=28, now=NOW
        )
        data = result["data"]
        self.assertEqual(
            data["eligible"][0]["exercise_id"], "ex_iso_lateral_chest_press"
        )
        self.assertEqual(data["recent_titles_not_in_library"], ["Custom Thing"])
        self.assertIn("goal:training_environment:4", result["receipt"]["record_refs"])
        self.assertTrue(
            all(
                sql.lstrip().startswith(("SELECT", "SET TRANSACTION"))
                for sql, _ in db.c.calls
            )
        )

    def test_options_without_environment_says_so(self):
        db = FakeDB([None, {"home_tz": "UTC"}, {"value": {}}, []])
        result = TrainerQueries(db, "alex").query(
            "options", patterns=["horizontal_push"], now=NOW
        )
        self.assertEqual(result["data"]["status"], "training_environment_missing")

    def test_options_requires_a_slot(self):
        db = FakeDB(
            [
                None,
                {"home_tz": "UTC"},
                {"value": {"training_environment": environment()}},
                [],
            ]
        )
        with self.assertRaises(ValueError):
            TrainerQueries(db, "alex").query("options", now=NOW)


if __name__ == "__main__":
    unittest.main()
