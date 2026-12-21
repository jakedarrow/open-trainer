"""Regression coverage for source identity and pagination."""

import copy
import unittest
from datetime import datetime
from unittest.mock import MagicMock

from trainer.workout_history import (
    canonical_hevy_workout,
    fetch_hevy_window,
)


TAXONOMY = {"bench": {"hevy_name": "Bench Press (Barbell)"}}


def workout(workout_id="w1", start="2026-10-06T10:00:00Z"):
    return {
        "id": workout_id,
        "title": "Lift",
        "start_time": start,
        "end_time": start.replace("10:00:00", "10:30:00"),
        "exercises": [
            {
                "title": "Bench Press (Barbell)",
                "exercise_template_id": "barbell",
                "sets": [
                    {"weight_kg": 20, "reps": 8, "type": "warmup"},
                    {"weight_kg": 40, "reps": 10, "type": "normal"},
                ],
            },
            {
                "title": "Decline Bench Press (Machine)",
                "exercise_template_id": "machine",
                "sets": [{"weight_kg": 80, "reps": 12, "type": "normal"}],
            },
        ],
    }


class TestWorkoutHistory(unittest.TestCase):
    def test_distinct_exercises_preserve_all_sets_and_exact_measurements(self):
        header, sets = canonical_hevy_workout(workout(), TAXONOMY)
        self.assertEqual(header["duration_min"], 30)
        self.assertEqual(len(sets), 3)
        self.assertEqual(len({s["external_id"] for s in sets}), 3)
        self.assertEqual(sets[0]["set_type"], "warmup")
        self.assertEqual(sets[0]["weight_kg"], 20)
        self.assertEqual(sets[1]["exercise_id"], "bench")
        self.assertNotEqual(sets[2]["exercise_id"], "bench")

    def test_repeated_exercise_occurrences_do_not_overwrite(self):
        raw = workout()
        raw["exercises"].append(copy.deepcopy(raw["exercises"][0]))
        _, sets = canonical_hevy_workout(raw, TAXONOMY)
        self.assertEqual(len({s["external_id"] for s in sets}), 5)

    def test_invalid_timestamps_fail_instead_of_fabricating_duration(self):
        for end in ("2026-10-06T09:00:00Z", "invalid", "2026-10-06T11:00:00"):
            with self.subTest(end=end):
                raw = workout()
                raw["end_time"] = end
                with self.assertRaises(ValueError):
                    canonical_hevy_workout(raw, TAXONOMY)

    def test_pagination_includes_second_page_and_existing_cursor_workouts(self):
        bridge = MagicMock()
        bridge.get_workouts.side_effect = [[workout("a")], [workout("b")], []]
        result = fetch_hevy_window(
            bridge, datetime.fromisoformat("2026-10-05T00:00:00Z")
        )
        self.assertEqual([w["id"] for w in result], ["a", "b"])
        self.assertEqual(bridge.get_workouts.call_count, 3)

    def test_pagination_failure_does_not_return_partial_success(self):
        bridge = MagicMock()
        bridge.get_workouts.side_effect = [[workout()], RuntimeError("API unavailable")]
        with self.assertRaises(RuntimeError):
            fetch_hevy_window(bridge, datetime.fromisoformat("2026-10-05T00:00:00Z"))

    def test_repeated_page_fails_instead_of_looping(self):
        bridge = MagicMock()
        bridge.get_workouts.return_value = [workout()]
        with self.assertRaisesRegex(ValueError, "repeated"):
            fetch_hevy_window(bridge, datetime.fromisoformat("2026-10-05T00:00:00Z"))
