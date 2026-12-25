"""Unit tests for pure-function strength analytics (M1)."""

from datetime import date, datetime, timedelta, timezone
import time
import unittest

from trainer import exercise_library, strength_analytics as sa

UTC = timezone.utc
LB_PER_KG = 2.2046226218


def kg(lb: float) -> float:
    return round(lb / LB_PER_KG, 3)


def make_set(
    exercise_id: str,
    title: str,
    weight_kg: float | None,
    reps: int,
    performed_at: datetime,
    *,
    rpe: float | None = None,
    set_type: str = "normal",
) -> dict:
    return {
        "exercise_id": exercise_id,
        "exercise_title": title,
        "weight_kg": weight_kg,
        "reps": reps,
        "rpe": rpe,
        "set_type": set_type,
        "performed_at": performed_at,
    }


class StrengthAnalyticsTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 24, 18, 0, tzinfo=UTC)
        self.library = exercise_library.load()

    def test_100_percent_strength_taxonomy_coverage(self):
        orphans = []
        strength_count = 0
        for eid, entry in self.library.items():
            if entry.get("modality") != "strength":
                continue
            strength_count += 1
            w = sa.axis_weights(eid, entry, entry.get("hevy_name"))
            if not any(v >= 1.0 and k in sa.AXES for k, v in w.items()):
                orphans.append((eid, entry.get("movement_pattern"), w))
        self.assertGreaterEqual(strength_count, 70)
        self.assertEqual(orphans, [], f"Orphaned strength exercises: {orphans}")

    def test_current_vs_peak_invariant(self):
        # Benched 250 lb 180 days ago and 205 lb 5 days ago (single reps -> exact e1RM)
        sets = [
            make_set(
                "ex_bench_press",
                "Bench Press (Barbell)",
                kg(250),
                1,
                self.now - timedelta(days=180),
            ),
            make_set(
                "ex_bench_press",
                "Bench Press (Barbell)",
                kg(205),
                1,
                self.now - timedelta(days=5),
            ),
        ]
        res = sa.analyze_strength(sets, as_of=self.now, library=self.library)
        bench = res["exercises"]["ex_bench_press"]
        self.assertEqual(bench["status"], "active")
        self.assertAlmostEqual(bench["current_e1rm_kg"] * LB_PER_KG, 205.0, delta=0.5)
        self.assertAlmostEqual(bench["peak_e1rm_kg"] * LB_PER_KG, 250.0, delta=0.5)
        self.assertAlmostEqual(bench["delta_from_peak_pct"], -18.0, delta=0.5)

    def test_rpe_adjusted_e1rm_higher_at_rpe_8_than_rpe_10(self):
        w = kg(185)
        e1rm_rpe8 = sa.estimate_1rm(w, 8, rpe=8.0)
        e1rm_rpe10 = sa.estimate_1rm(w, 8, rpe=10.0)
        e1rm_10rm = sa.estimate_1rm(w, 10)
        self.assertIsNotNone(e1rm_rpe8)
        self.assertIsNotNone(e1rm_rpe10)
        self.assertGreater(e1rm_rpe8, e1rm_rpe10)
        # 8 reps @ RPE 8 == effective 10RM
        self.assertAlmostEqual(e1rm_rpe8, e1rm_10rm, delta=0.05)

    def test_warmup_and_over_12_reps_excluded_from_e1rm(self):
        self.assertIsNone(sa.estimate_1rm(kg(135), 8, set_type="warmup"))
        self.assertIsNone(sa.estimate_1rm(kg(135), 15, set_type="normal"))
        self.assertIsNotNone(sa.estimate_1rm(kg(135), 12, set_type="normal"))

    def test_single_rep_max_returns_exact_load(self):
        self.assertAlmostEqual(sa.estimate_1rm(100.0, 1, rpe=10.0), 100.0, places=2)
        self.assertAlmostEqual(sa.estimate_1rm(100.0, 1), 100.0, places=2)

    def test_bodyweight_pullup_unweighted_and_weighted(self):
        bw = kg(180)
        unweighted = sa.estimate_1rm(
            None, 8, exercise_id="ex_pull_up", bodyweight_kg=bw
        )
        weighted = sa.estimate_1rm(
            kg(25), 8, exercise_id="ex_pull_up", bodyweight_kg=bw
        )
        expected_unweighted = bw * (1.0 + 8.0 / 30.0)
        expected_weighted = (bw + kg(25)) * (1.0 + 8.0 / 30.0)
        self.assertAlmostEqual(unweighted, expected_unweighted, delta=0.1)
        self.assertAlmostEqual(weighted, expected_weighted, delta=0.1)
        self.assertGreater(weighted, unweighted)

    def test_bodyweight_dip_and_chinup_use_bodyweight(self):
        bw = 80.0
        self.assertAlmostEqual(
            sa.effective_load_kg("ex_chin_up", 0.0, bw), 80.0, places=2
        )
        self.assertAlmostEqual(
            sa.effective_load_kg("ex_chest_dip", 15.0, bw), 95.0, places=2
        )
        self.assertAlmostEqual(
            sa.effective_load_kg("ex_triceps_dip", None, bw), 80.0, places=2
        )

    def test_fractional_hard_sets_invariant_bench_press(self):
        t = self.now - timedelta(days=2)
        sets = [
            make_set(
                "ex_bench_press", "Bench Press (Barbell)", 40, 10, t, set_type="warmup"
            ),
            make_set(
                "ex_bench_press", "Bench Press (Barbell)", 60, 5, t, set_type="warmup"
            ),
            make_set(
                "ex_bench_press", "Bench Press (Barbell)", 85, 8, t, set_type="normal"
            ),
            make_set(
                "ex_bench_press", "Bench Press (Barbell)", 85, 8, t, set_type="normal"
            ),
            make_set(
                "ex_bench_press", "Bench Press (Barbell)", 85, 8, t, set_type="normal"
            ),
        ]
        counts = sa.compute_fractional_sets(
            sets, library=self.library, start=self.now - timedelta(days=7), end=self.now
        )
        self.assertEqual(counts["chest"], 3.0)
        self.assertEqual(counts["shoulders"], 1.5)
        self.assertEqual(counts["arms"], 1.5)
        self.assertEqual(counts["back"], 0.0)
        self.assertEqual(counts["quads"], 0.0)
        self.assertEqual(counts["posterior"], 0.0)

    def test_high_rep_sets_count_for_volume_not_e1rm(self):
        t = self.now - timedelta(days=2)
        sets = [
            make_set("ex_leg_extension", "Leg Extension (Machine)", 50, 20, t),
            make_set("ex_leg_extension", "Leg Extension (Machine)", 50, 18, t),
        ]
        res = sa.analyze_strength(sets, as_of=self.now, library=self.library)
        self.assertIsNone(res["exercises"]["ex_leg_extension"]["current_e1rm_kg"])
        quads = next(a for a in res["axes"] if a["axis"] == "quads")
        self.assertEqual(quads["last_7d_hard_sets"], 2.0)

    def test_stale_decay_past_42_and_90_days(self):
        sets_50d = [
            make_set(
                "ex_barbell_squat",
                "Squat (Barbell)",
                140.0,
                1,
                self.now - timedelta(days=50),
            )
        ]
        sets_120d = [
            make_set(
                "ex_barbell_squat",
                "Squat (Barbell)",
                140.0,
                1,
                self.now - timedelta(days=120),
            )
        ]
        r50 = sa.analyze_strength(sets_50d, as_of=self.now, library=self.library)[
            "exercises"
        ]["ex_barbell_squat"]
        r120 = sa.analyze_strength(sets_120d, as_of=self.now, library=self.library)[
            "exercises"
        ]["ex_barbell_squat"]
        self.assertEqual(r50["status"], "stale")
        self.assertEqual(r120["status"], "stale")
        self.assertLess(r50["current_e1rm_kg"], 140.0)
        self.assertLess(r120["current_e1rm_kg"], r50["current_e1rm_kg"])
        self.assertGreaterEqual(
            r120["current_e1rm_kg"], 140.0 * sa.STALE_DECAY_FLOOR - 0.1
        )

    def test_60_day_ghost_snapshot_and_progression(self):
        sets = [
            make_set(
                "ex_bench_press",
                "Bench Press (Barbell)",
                100.0,
                1,
                self.now - timedelta(days=70),
            ),
            make_set(
                "ex_bench_press",
                "Bench Press (Barbell)",
                110.0,
                1,
                self.now - timedelta(days=5),
            ),
        ]
        res = sa.analyze_strength(sets, as_of=self.now, library=self.library)
        bench = res["exercises"]["ex_bench_press"]
        self.assertAlmostEqual(bench["ghost_60d_e1rm_kg"], 100.0, places=2)
        self.assertAlmostEqual(bench["current_e1rm_kg"], 110.0, places=2)
        self.assertAlmostEqual(bench["progression_60d_pct"], 10.0, places=1)
        chest = next(a for a in res["axes"] if a["axis"] == "chest")
        self.assertAlmostEqual(chest["progression_pct"], 10.0, places=1)

    def test_empty_history_returns_clean_untested_axes(self):
        res = sa.analyze_strength([], as_of=self.now, library=self.library)
        self.assertEqual(len(res["axes"]), 6)
        for ax in res["axes"]:
            self.assertEqual(ax["status"], "untested")
            self.assertEqual(ax["weekly_hard_sets"], 0.0)
        self.assertEqual(
            res["balance_ratios"]["push_pull"]["status"], "insufficient_data"
        )

    def test_balance_ratios_push_pull_and_quad_posterior(self):
        t = self.now - timedelta(days=3)
        sets = (
            [
                make_set("ex_bench_press", "Bench Press (Barbell)", 80, 8, t)
                for _ in range(4)
            ]
            + [
                make_set("ex_bent_over_row", "Bent Over Row (Barbell)", 70, 8, t)
                for _ in range(4)
            ]
            + [
                make_set("ex_barbell_squat", "Squat (Barbell)", 110, 5, t)
                for _ in range(4)
            ]
            + [
                make_set(
                    "ex_romanian_deadlift_bb", "Romanian Deadlift (Barbell)", 100, 6, t
                )
                for _ in range(4)
            ]
        )
        res = sa.analyze_strength(sets, as_of=self.now, library=self.library)
        self.assertEqual(res["balance_ratios"]["push_pull"]["status"], "balanced")
        self.assertEqual(res["balance_ratios"]["quad_posterior"]["status"], "balanced")

    def test_rolling_bodyweight_lookup_by_date(self):
        bw_map = {
            date(2026, 12, 20): 82.0,
            date(2026, 12, 22): 84.0,
        }
        sets = [
            make_set(
                "ex_pull_up",
                "Pull Up",
                None,
                1,
                datetime(2026, 12, 23, 12, 0, tzinfo=UTC),
            )
        ]
        res = sa.analyze_strength(
            sets, as_of=self.now, library=self.library, bw_by_day_kg=bw_map
        )
        self.assertAlmostEqual(
            res["exercises"]["ex_pull_up"]["current_e1rm_kg"], 83.0, places=2
        )

    def test_custom_exercise_title_fallback(self):
        sets = [
            make_set(
                "custom_incline_smith",
                "Smith Incline Chest Press",
                80.0,
                8,
                self.now - timedelta(days=2),
            )
        ]
        res = sa.analyze_strength(sets, as_of=self.now, library=self.library)
        chest = next(a for a in res["axes"] if a["axis"] == "chest")
        self.assertEqual(chest["last_7d_hard_sets"], 1.0)

    def test_performance_10000_sets_under_150ms(self):
        base = self.now - timedelta(days=90)
        sets = [
            make_set(
                "ex_bench_press" if i % 2 == 0 else "ex_barbell_squat",
                "Bench Press (Barbell)" if i % 2 == 0 else "Squat (Barbell)",
                80.0 + (i % 40),
                5 + (i % 6),
                base + timedelta(minutes=i * 12),
                rpe=8.0,
            )
            for i in range(10000)
        ]
        t0 = time.perf_counter()
        res = sa.analyze_strength(sets, as_of=self.now, library=self.library)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        self.assertEqual(len(res["axes"]), 6)
        self.assertLess(elapsed_ms, 150.0, f"Too slow: {elapsed_ms:.1f} ms")


if __name__ == "__main__":
    unittest.main()
