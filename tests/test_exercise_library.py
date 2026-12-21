import csv
import json
from pathlib import Path
import unittest

from trainer import exercise_library as library
from trainer.strength_exposure import classification_index, classify

ROOT = Path(__file__).resolve().parents[1]

# Titles the athlete has logged in Hevy or that recent programs prescribed. Every one
# must resolve to exactly one entry; add an entry or alias rather than a
# special case in code.
KNOWN_TITLES = [
    "Bench Press (Barbell)",
    "Overhead Press (Barbell)",
    "Squat (Barbell)",
    "Deadlift (Barbell)",
    "Iso-Lateral Chest Press (Machine)",
    "T Bar Row",
    "Front Squat",
    "Decline Bench Press (Machine)",
    "Leg Press (Machine)",
    "Chest Fly (Dumbbell)",
    "Bench Press (Dumbbell)",
    "Seated Chest Flys (Cable)",
    "Lunge (Dumbbell)",
    "Back Extension (Hyperextension)",
    "Triceps Pushdown",
    "Romanian Deadlift (Barbell)",
    "Sled Push",
    "Shrug (Machine)",
    "Bent Over Row (Barbell)",
    "Shoulder Press (Dumbbell)",
    "Pull Up",
    "Wall Sit",
    "Incline Chest Press (Machine)",
    "Bulgarian Split Squat",
    "Bulgarian Split Squat (Dumbbell)",
    "Body Weight ATG Split Squat",
    "Overhead Press (Dumbbell)",
    "Chin Up",
    "Lat Pulldown (Cable)",
    "Pistol Squat",
    "Bicep Curl (Cable)",
    "Incline Chest Fly (Dumbbell)",
    "Chest Supported Incline Row (Dumbbell)",
    "Single Leg Standing Calf Raise",
    "Tibialus Raise",
    "L-Sit Hold",
    "Stair Machine",
    "Decline Push Up",
    "Standing Calf Raise (Machine)",
    "Backward Walk",
    "FHL Calf Raise",
    "KOT Calf Raise",
    "Patrick Step",
    "Elephant Walk",
    "Stretching",
    "Back Extension (Weighted Hyperextension)",
    "Chest Fly (Machine)",
    "Pendulum Squat (Machine)",
    "Seated Calf Raise",
    "Triceps Dip",
    "Backward sled drag (pull while walking backward)",
    "Lateral Raise (Cable)",
    "Sled Push/Pull",
    "Cable Crunch",
    "Seated Leg Curl (Machine)",
    "Side Plank",
    "Step Down (Low Box)",
    "Pendlay Row (Barbell)",
    "Seated Cable Row - V Grip (Cable)",
    "Triceps Rope Pushdown",
    "Bench Press (Cable)",
    "Incline Bench Press (Barbell)",
    "Incline Bench Press (Dumbbell)",
    "Face Pull",
    "Romanian Deadlift (Dumbbell)",
]

# The exposure classification that strength_exposure.py used to hardcode. The
# library must keep classifying these the same way.
FORMER_EXPOSURE_OVERRIDES = {
    "horizontal_push": [
        "Bench Press (Barbell)",
        "Bench Press (Dumbbell)",
        "Bench Press (Cable)",
        "Chest Press (Machine)",
        "Push Up",
        "Push Ups",
    ],
    "vertical_push": [
        "Overhead Press (Barbell)",
        "Shoulder Press (Dumbbell)",
        "Shoulder Press (Machine)",
        "Seated Overhead Press (Barbell)",
        "Arnold Press (Dumbbell)",
    ],
    "incline_push": [
        "Incline Bench Press (Barbell)",
        "Incline Bench Press (Dumbbell)",
        "Incline Dumbbell Press",
    ],
    "dip": [
        "Triceps Dip",
        "Chest Dip",
        "Dip",
        "Dips",
        "Triceps Dip (Assisted)",
        "Chest Dip (Assisted)",
        "Dip (Assisted)",
        "Dip (Weighted)",
        "Bench Dip",
        "Triceps Dip (Weighted)",
        "Chest Dip (Weighted)",
    ],
    "elbow_extension_isolation": [
        "Triceps Rope Pushdown",
        "Triceps Pushdown",
        "Triceps Extension (Cable)",
        "Triceps Extension (Dumbbell)",
        "Skullcrusher (Barbell)",
        "Skullcrusher (Dumbbell)",
    ],
}


class ExerciseLibraryTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.lib = library.load()
        cls.index = library.name_index(cls.lib)

    def test_library_has_no_integrity_problems(self):
        self.assertEqual(library.validate(self.lib), [])

    def test_known_titles_resolve_to_one_entry(self):
        missing = [
            t for t in KNOWN_TITLES if library.resolve(t, index=self.index) is None
        ]
        self.assertEqual(missing, [])

    def test_logged_history_resolves_when_present(self):
        path = ROOT / "data" / "workout_data.csv"
        if not path.is_file():
            self.skipTest("private Hevy export not present")
        with path.open(newline="") as handle:
            logged = {row["exercise_title"] for row in csv.DictReader(handle)}
        self.assertEqual(
            sorted(t for t in logged if library.resolve(t, index=self.index) is None),
            [],
        )

    def test_every_routine_exercise_has_a_hevy_template(self):
        # recorded with `scripts/check_hevy_names.py --record`, which also
        # checks the live catalog. A renamed or new entry must match a title there.
        titles = json.loads(library.HEVY_TITLES_PATH.read_text(encoding="utf-8"))
        self.assertEqual(
            library.unmatched_in_hevy(library.load(), titles, built_in_only=True), []
        )

    def test_cardio_warmups_have_a_hevy_template(self):
        titles = json.loads(library.HEVY_TITLES_PATH.read_text(encoding="utf-8"))
        for title, key in (
            ("Cycling", "ex_cycling_indoor_spin"),
            ("Walking", "ex_walking"),
            ("Stair Machine (Steps)", "ex_stair_climber"),
            ("Treadmill", "ex_running_treadmill"),
        ):
            self.assertIn(title, titles)
            self.assertEqual(library.resolve(title, index=self.index), key)

    def test_only_cardio_may_lack_a_hevy_template(self):
        lib = {
            k: dict(self.lib[k], hevy_name="Not In Hevy")
            for k in ("ex_bench_press", "ex_basketball")
        }
        self.assertEqual(
            library.unmatched_in_hevy(lib, []),
            [("ex_bench_press", "Not In Hevy", "missing")],
        )

    def test_old_names_still_resolve_after_hevy_renames(self):
        for old, key in (
            ("Incline Dumbbell Press", "ex_incline_dumbbell_press"),
            ("Pec Deck Fly (Machine)", "ex_chest_fly_machine"),
            ("Sled Pull / Drag", "ex_sled_drag"),
            ("Stationary Bike / Spin", "ex_cycling_indoor_spin"),
            ("Treadmill Running", "ex_running_treadmill"),
            ("Band Pull-Apart", "ex_band_pull_apart"),
            ("Chest Supported Row (Machine)", "ex_chest_supported_row"),
        ):
            self.assertEqual(library.resolve(old, index=self.index), key)

    def test_equipment_variants_stay_distinct(self):
        def r(t):
            return library.resolve(t, index=self.index)

        self.assertNotEqual(r("Bench Press (Barbell)"), r("Bench Press (Dumbbell)"))
        self.assertNotEqual(
            r("Iso-Lateral Chest Press (Machine)"), r("Pec Deck Fly (Machine)")
        )
        self.assertNotEqual(r("Triceps Pushdown"), r("Cable Face Pull"))
        self.assertNotEqual(
            r("Bulgarian Split Squat"), r("Bulgarian Split Squat (Dumbbell)")
        )

    def test_resolution_ignores_case_punctuation_and_order(self):
        self.assertEqual(
            library.resolve("barbell bench press", index=self.index), "ex_bench_press"
        )
        self.assertEqual(library.resolve("T-Bar Row", index=self.index), "ex_t_bar_row")

    def test_exposure_classification_matches_former_overrides(self):
        index = classification_index(self.lib)
        wrong = {
            t: classify(t, index)
            for p, names in FORMER_EXPOSURE_OVERRIDES.items()
            for t in names
            if classify(t, index) != p
        }
        self.assertEqual(wrong, {})

    def test_validate_reports_dangling_swaps_and_ambiguous_titles(self):
        entry = dict(self.lib["ex_bench_press"])
        broken = {"ex_bench_press": entry, "ex_copy": dict(entry, tier_actions={})}
        entry["tier_actions"] = {"tier_3_swap": {"exercise_id": "ex_missing"}}
        problems = "\n".join(library.validate(broken))
        self.assertIn("points to missing ex_missing", problems)
        self.assertIn("is claimed by", problems)


if __name__ == "__main__":
    unittest.main()
