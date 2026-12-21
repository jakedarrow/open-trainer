import copy
from datetime import datetime, timedelta, timezone
import unittest
from unittest import mock

from trainer import exercise_library
from trainer import strength_exposure
from trainer.strength_exposure import (
    analyze_strength_exposure,
    validate_planned_sessions,
)

UTC = timezone.utc
SUNDAY = datetime(2026, 10, 25, 23, 25, tzinfo=UTC)
MONDAY = datetime(2026, 10, 27, 3, 22, tzinfo=UTC)
NOW = datetime(2026, 10, 28, 2, tzinfo=UTC)
TAX = {
    "bench": {
        "hevy_name": "Bench Press (Barbell)",
        "movement_pattern": "horizontal_push",
    },
    "ohp": {
        "hevy_name": "Shoulder Press (Dumbbell)",
        "movement_pattern": "vertical_push",
    },
    "row": {
        "hevy_name": "Bent Over Row (Barbell)",
        "movement_pattern": "horizontal_pull",
    },
    "leg": {
        "hevy_name": "Leg Press (Machine)",
        "movement_pattern": "bilateral_knee_dominant",
    },
    "dip": {"hevy_name": "Triceps Dip", "movement_pattern": "dip"},
    "pushdown": {
        "hevy_name": "Triceps Rope Pushdown",
        "movement_pattern": "elbow_extension_isolation",
    },
}


def session(identity, start, exercises, title="Upper Pull"):
    return {
        "id": identity,
        "evidence_ref": "workout:hevy:" + identity,
        "kind": "lift",
        "source": "hevy",
        "notes": title,
        "start_time": start.isoformat(),
        "end_time": (start + timedelta(minutes=32)).isoformat(),
        "sets": [
            {
                "external_id": f"{identity}:{name}:{i}",
                "exercise_title": name,
                "set_type": "normal",
                "reps": 15,
                "weight_kg": None,
                "rpe": None,
            }
            for name, count in exercises
            for i in range(count)
        ],
    }


class ExposureTests(unittest.TestCase):
    def setUp(self):
        self.sun = session(
            "sun", SUNDAY, [("Bent Over Row (Barbell)", 3), ("Triceps Dip", 3)]
        )
        self.mon = session(
            "mon",
            MONDAY,
            [("Bench Press (Barbell)", 3), ("Shoulder Press (Dumbbell)", 3)],
            "Push A",
        )

    def analyze(self, rows, **kwargs):
        return analyze_strength_exposure(rows, NOW, taxonomy=TAX, **kwargs)

    def test_sunday_pull_dips_and_monday_pressing_regression(self):
        result = self.analyze([self.sun, self.mon])
        pair = result["overlap_reviews"][0]
        self.assertEqual(pair["earlier_sets"], 3)
        self.assertEqual(pair["later_sets"], 6)
        self.assertEqual(pair["earlier_exercises"][0]["exercise_title"], "Triceps Dip")
        self.assertAlmostEqual(pair["gap_hours"], 27.42, places=2)

    def test_renaming_session_cannot_hide_dips(self):
        a = self.analyze([self.sun, self.mon])
        self.sun["notes"] = "Rest / legs / anything"
        b = self.analyze([self.sun, self.mon])
        self.assertEqual(a["overlap_reviews"], b["overlap_reviews"])

    def test_without_dips_pull_day_is_not_pressing(self):
        s = session("sun", SUNDAY, [("Bent Over Row (Barbell)", 3)])
        self.assertFalse(self.analyze([s, self.mon])["overlap_reviews"])

    def test_warmups_not_counted(self):
        for s in self.sun["sets"]:
            if s["exercise_title"] == "Triceps Dip":
                s["set_type"] = "warmup"
        self.assertFalse(self.analyze([self.sun, self.mon])["overlap_reviews"])

    def test_duplicate_set_ids_not_double_counted(self):
        self.sun["sets"] += copy.deepcopy(self.sun["sets"])
        self.assertEqual(self.analyze([self.sun])["sessions"][0]["pressing_sets"], 3)

    def test_unknown_exercise_is_explicit_not_assumed_rest(self):
        result = self.analyze([session("x", SUNDAY, [("Custom mystery exercise", 3)])])
        self.assertEqual(
            result["unmapped"][0]["exercises"], ["Custom mystery exercise"]
        )

    def test_leg_press_is_not_classified_as_upper_body_press(self):
        result = self.analyze([session("x", SUNDAY, [("Leg Press (Machine)", 3)])])
        self.assertEqual(result["sessions"][0]["pressing_sets"], 0)
        self.assertFalse(result["unmapped"])

    def test_triceps_isolation_is_separate_from_press_sets(self):
        result = self.analyze([session("x", SUNDAY, [("Triceps Rope Pushdown", 3)])])
        self.assertEqual(result["sessions"][0]["pressing_sets"], 0)
        self.assertEqual(result["sessions"][0]["direct_triceps_sets"], 3)

    def test_missing_sets_are_unknown_not_zero_exposure(self):
        s = session("x", SUNDAY, [])
        s["source"] = "apple_health"
        self.assertEqual(self.analyze([s])["missing_details"], ["workout:hevy:x"])

    def test_no_injury_or_effort_inferred_from_count(self):
        result = self.analyze([self.sun, self.mon])
        self.assertTrue(result["sessions"][0]["effort_unknown"])
        self.assertIn("counts alone", result["overlap_reviews"][0]["decision_required"])

    def test_prepublication_replay_catches_next_day_dips(self):
        # At Sunday night, Monday has not happened: proposed prescription is
        # explicit input, not leaked future completed workout data.
        now = SUNDAY + timedelta(hours=2)
        planned = [
            {
                "id": "monday",
                "start_time": MONDAY.isoformat(),
                "end_time": (MONDAY + timedelta(hours=1)).isoformat(),
                "title": "Push A",
                "exercises": [
                    {
                        "exercise_title": "Bench Press (Barbell)",
                        "sets": [{"reps": 12}] * 3,
                    }
                ],
            }
        ]
        result = analyze_strength_exposure(
            [self.sun], now, planned=planned, taxonomy=TAX
        )
        self.assertTrue(result["overlap_reviews"][0]["includes_proposed_session"])
        self.assertEqual(result["overlap_reviews"][0]["later_sets"], 3)

    def test_future_completed_rows_are_not_used_in_historical_replay(self):
        result = analyze_strength_exposure(
            [self.sun, self.mon], SUNDAY + timedelta(hours=2), taxonomy=TAX
        )
        self.assertEqual(len(result["sessions"]), 1)

    def test_naive_or_past_proposed_time_rejected(self):
        base = {
            "id": "x",
            "start_time": "2026-10-27T10:00:00",
            "end_time": "2026-10-27T11:00:00",
            "exercises": [{"exercise_title": "Triceps Dip", "sets": [{}]}],
        }
        with self.assertRaises(ValueError):
            validate_planned_sessions([base], NOW)

    def test_over_48_hours_not_flagged_but_still_visible(self):
        self.mon = session(
            "mon", SUNDAY + timedelta(hours=60), [("Bench Press (Barbell)", 3)]
        )
        self.assertFalse(self.analyze([self.sun, self.mon])["overlap_reviews"])

    def test_input_workouts_not_mutated(self):
        before = copy.deepcopy(self.sun)
        self.analyze([self.sun])
        self.assertEqual(self.sun, before)


# The narrow title->pattern mapping strength_exposure.py used before it switched to
# exercise_library.resolve. Kept here only to prove upper-body outputs are unchanged.
def legacy_index(taxonomy):
    result = {}
    for item in taxonomy.values():
        pattern = item.get("movement_pattern")
        if not pattern:
            continue
        for name in exercise_library.titles(item):
            result.setdefault(exercise_library.exercise_name(name), set()).add(pattern)
    return result


def legacy_classify(title, index):
    matches = index.get(exercise_library.exercise_name(title), set())
    return next(iter(matches)) if len(matches) == 1 else None


NEW_KEYS = {"lower_body_sets", "lower_body_exercises", "sessions_with_lower_body"}


def without_new_keys(value):
    if isinstance(value, dict):
        return {k: without_new_keys(v) for k, v in value.items() if k not in NEW_KEYS}
    if isinstance(value, list):
        return [without_new_keys(v) for v in value]
    return value


# the athlete's Nov 19 push, Nov 23 unplanned and Nov 25 lifts, using real library titles.
REAL = [
    session(
        "nov19",
        datetime(2026, 11, 20, 2, 37, tzinfo=UTC),
        [
            ("Incline Bench Press (Barbell)", 4),
            ("Seated Chest Flys (Cable)", 4),
            ("Triceps Dip", 3),
            ("Shoulder Press (Dumbbell)", 3),
            ("Back Extension (Hyperextension)", 2),
        ],
        "Evening workout",
    ),
    session(
        "nov23",
        datetime(2026, 11, 24, 5, 27, tzinfo=UTC),
        [
            ("Bench Press (Barbell)", 3),
            ("Seated Calf Raise", 3),
            ("Cable Crunch", 3),
            ("Triceps Rope Pushdown", 3),
        ],
        "Evening workout",
    ),
    session(
        "nov25",
        datetime(2026, 11, 25, 23, 50, tzinfo=UTC),
        [
            ("Step Down (Low Box)", 2),
            ("Tibialus Raise", 2),
            ("Squat (Barbell)", 3),
            ("Lateral Raise (Cable)", 3),
            ("Bench Press (Barbell)", 3),
            ("Cable Crunch", 3),
            ("Lat Pulldown (Cable)", 3),
            ("Romanian Deadlift (Barbell)", 3),
            ("Leg Extension (Machine)", 2),
            ("Sled Push/Pull", 3),
        ],
        "Wed Nov 25 • Legs A + Chest",
    ),
]
REAL_NOW = datetime(2026, 11, 27, 12, tzinfo=UTC)


class LibraryClassificationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.lib = exercise_library.load()

    def test_every_library_title_classifies_as_before(self):
        old = legacy_index(self.lib)
        new = strength_exposure.classification_index(self.lib)
        titles = [
            t for item in self.lib.values() for t in exercise_library.titles(item)
        ]
        changed = {
            t: (legacy_classify(t, old), strength_exposure.classify(t, new))
            for t in titles
            if legacy_classify(t, old) != strength_exposure.classify(t, new)
        }
        self.assertEqual(changed, {})

    def test_upper_body_outputs_unchanged_from_legacy_mapping(self):
        new = analyze_strength_exposure(copy.deepcopy(REAL), REAL_NOW)
        with (
            mock.patch.object(strength_exposure, "classification_index", legacy_index),
            mock.patch.object(strength_exposure, "classify", legacy_classify),
        ):
            old = analyze_strength_exposure(copy.deepcopy(REAL), REAL_NOW)
        self.assertEqual(
            without_new_keys(new["sessions"]), without_new_keys(old["sessions"])
        )
        self.assertEqual(new["overlap_reviews"], old["overlap_reviews"])
        self.assertEqual(
            without_new_keys(new["recent_7_days"]),
            without_new_keys(old["recent_7_days"]),
        )
        self.assertEqual(new["recent_7_days"]["pressing_sets"], 6)
        self.assertEqual(new["recent_7_days"]["direct_triceps_sets"], 3)
        self.assertEqual(
            [(p["earlier_ref"], p["later_ref"]) for p in new["overlap_reviews"]],
            [("workout:hevy:nov23", "workout:hevy:nov25")],
        )
        self.assertEqual(new["unmapped"], [])

    def test_leg_exercises_are_classified_and_counted(self):
        result = analyze_strength_exposure(copy.deepcopy(REAL), REAL_NOW)
        nov25 = next(s for s in result["sessions"] if s["id"] == "nov25")
        self.assertEqual(
            nov25["lower_body_sets"],
            {
                "knee_dominant": 7,
                "hip_dominant": 3,
                "calf_ankle": 2,
                "lower_body_conditioning": 3,
            },
        )
        self.assertEqual(
            {e["exercise_title"]: e["group"] for e in nov25["lower_body_exercises"]}[
                "Squat (Barbell)"
            ],
            "knee_dominant",
        )
        self.assertEqual(nov25["pressing_sets"], 3)  # leg work never counts as pressing
        self.assertEqual(
            result["recent_7_days"]["lower_body_sets"],
            {
                "knee_dominant": 7,
                "hip_dominant": 3,
                "calf_ankle": 5,
                "lower_body_conditioning": 3,
            },
        )
        self.assertEqual(result["recent_7_days"]["sessions_with_lower_body"], 2)


if __name__ == "__main__":
    unittest.main()
