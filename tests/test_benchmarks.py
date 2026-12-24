"""Unit tests for open-data strength & aerobic benchmark engine (M2)."""

from datetime import date, datetime, timedelta, timezone
import unittest

from trainer import benchmarks as bm, strength_analytics as sa

UTC = timezone.utc
LB_PER_KG = 2.2046226218


class BenchmarksTests(unittest.TestCase):
    def test_static_data_size_and_attributions(self):
        size_kb = bm.DATA_PATH.stat().st_size / 1024.0
        self.assertLess(
            size_kb, 35.0, f"benchmarks_v1.json too large: {size_kb:.1f} KB"
        )
        data = bm.load_benchmarks()
        self.assertIn(
            "https://www.openpowerlifting.org",
            data["attributions"]["openpowerlifting"]["citation"],
        )
        self.assertIn("CC0", data["attributions"]["openpowerlifting"]["license"])
        self.assertIn("Kaminsky", data["attributions"]["vo2_max"]["citation"])
        # The hand-set norms must never be presented as sourced data.
        self.assertEqual(data["attributions"]["allometric_norms"]["kind"], "estimate")
        self.assertLess(data["verification"]["formula_max_dots_diff"], 0.05)

    def test_dots_formula_matches_published_reference_vectors(self):
        # Cross-checked against official OpenPowerlifting CSV (max diff 0.005 across 500 rows)
        # Real OpenPowerlifting CSV Row 2: M, 88.1 kg, 455 kg total -> Dots 297.43, Goodlift 61.13
        self.assertAlmostEqual(bm.dots_score(455.0, 88.1, "M"), 297.43, delta=0.05)
        self.assertAlmostEqual(bm.ipf_gl_score(455.0, 88.1, "M"), 61.13, delta=0.05)
        # Official DOTS polynomial vectors at 60 kg, 80 kg, 100 kg (M & F)
        self.assertAlmostEqual(bm.dots_score(450.0, 60.0, "M"), 379.82, delta=0.1)
        self.assertAlmostEqual(bm.dots_score(600.0, 80.0, "M"), 413.73, delta=0.1)
        self.assertAlmostEqual(bm.dots_score(700.0, 100.0, "M"), 430.86, delta=0.1)
        self.assertAlmostEqual(bm.dots_score(350.0, 60.0, "F"), 387.99, delta=0.1)
        self.assertAlmostEqual(bm.dots_score(420.0, 80.0, "F"), 395.74, delta=0.1)
        self.assertAlmostEqual(bm.dots_score(480.0, 100.0, "F"), 409.61, delta=0.1)

    def test_ipf_gl_score_reasonable_values(self):
        gl_m = bm.ipf_gl_score(600.0, 80.0, "M")
        gl_f = bm.ipf_gl_score(400.0, 60.0, "F")
        self.assertTrue(75.0 < gl_m < 95.0)
        self.assertTrue(75.0 < gl_f < 100.0)

    def test_honest_baseline_separation(self):
        # 225 lb bench at 180 lb male age 27
        bench_kg = 225.0 / LB_PER_KG
        bw_kg = 180.0 / LB_PER_KG
        p_gen = bm.score_lift(
            "bench", bench_kg, bw_kg, "M", age=27, baseline="general_pop"
        )["percentile"]
        p_tr = bm.score_lift("bench", bench_kg, bw_kg, "M", age=27, baseline="trained")[
            "percentile"
        ]
        p_opl = bm.score_lift(
            "bench", bench_kg, bw_kg, "M", age=27, baseline="openpowerlifting"
        )["percentile"]
        self.assertGreater(p_gen, p_tr)
        self.assertGreater(p_tr, p_opl)

    def test_monotonicity_and_bounds_across_all_baselines_and_sexes(self):
        for sex in ("M", "F"):
            for baseline in bm.VALID_BASELINES:
                for anchor in (
                    "squat",
                    "bench",
                    "deadlift",
                    "overhead_press",
                    "pull_up",
                ):
                    prev = 0.0
                    for load in (20.0, 40.0, 60.0, 90.0, 130.0, 180.0, 260.0, 400.0):
                        res = bm.score_lift(
                            anchor, load, 80.0, sex, age=27, baseline=baseline
                        )
                        pct = res["percentile"]
                        self.assertGreaterEqual(pct, 1.0)
                        self.assertLessEqual(pct, 99.0)
                        self.assertGreaterEqual(pct, prev)
                        prev = pct

    def test_missing_profile_never_silently_guesses(self):
        res_no_sex = bm.score_lift("bench", 100.0, 80.0, None, age=27)
        self.assertEqual(res_no_sex["status"], "missing_profile")
        self.assertEqual(res_no_sex["missing_fields"], ["sex"])

        res_no_bw = bm.score_lift("bench", 100.0, None, "M", age=27)
        self.assertEqual(res_no_bw["status"], "missing_profile")
        self.assertEqual(res_no_bw["missing_fields"], ["bodyweight"])

        res_all = bm.score_lift("bench", 100.0, None, None)
        self.assertEqual(res_all["missing_fields"], ["sex", "bodyweight", "age"])

        res_no_age = bm.score_lift("bench", 100.0, 80.0, "M")
        self.assertEqual(res_no_age["status"], "missing_profile")
        self.assertEqual(res_no_age["missing_fields"], ["age"])
        self.assertIsNone(res_no_age["percentile"])

    def test_missing_age_keeps_dots_points_but_not_the_percentile(self):
        res = bm.score_dots(150.0, 110.0, 190.0, 82.0, "M")
        self.assertEqual(res["status"], "missing_profile")
        self.assertEqual(res["missing_fields"], ["age"])
        self.assertEqual(
            res["dots"], bm.score_dots(150.0, 110.0, 190.0, 82.0, "M", age=27)["dots"]
        )
        self.assertEqual(res["total_kg"], 450.0)
        self.assertIsNotNone(res["ipf_gl"])
        self.assertIsNone(res["openpowerlifting_percentile"])
        self.assertIsNone(res["tier"])

    def test_dob_age_mapping_1999_06_15(self):
        age = bm.age_from_dob("1999-06-15", as_of=date(2026, 12, 24))
        self.assertEqual(age, 27)
        self.assertEqual(bm.strength_age_bracket(age), "24-39")
        self.assertEqual(bm.vo2_age_bracket(age), "20-29")

    def test_age_bracket_scaling_older_lifter_higher_percentile(self):
        p_27 = bm.score_lift("bench", 100.0, 80.0, "M", age=27, baseline="trained")[
            "percentile"
        ]
        p_55 = bm.score_lift("bench", 100.0, 80.0, "M", age=55, baseline="trained")[
            "percentile"
        ]
        self.assertGreater(p_55, p_27)

    def test_openpowerlifting_dots_scoring_and_incomplete_sbd(self):
        res = bm.score_dots(150.0, 110.0, 190.0, 82.0, "M", age=27)
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["age_bracket"], "24-39")
        self.assertGreater(res["sample_size"], 50000)
        self.assertTrue(1.0 <= res["openpowerlifting_percentile"] <= 99.0)

        inc = bm.score_dots(150.0, 110.0, None, 82.0, "M", age=27)
        self.assertEqual(inc["status"], "incomplete_sbd")
        self.assertEqual(inc["missing_fields"], ["deadlift"])

    def test_vo2_max_matches_published_friend_table_and_missing_profile(self):
        # Kaminsky 2015, Table 3: men 20-29 p50 = 48.0, p75 = 55.2; women p90 = 51.3
        res = bm.score_vo2_max(48.0, "M", 27)
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["age_bracket"], "20-29")
        self.assertAlmostEqual(res["percentile"], 50.0, delta=0.1)
        self.assertAlmostEqual(
            bm.score_vo2_max(55.2, "M", 27)["percentile"], 75.0, delta=0.1
        )
        self.assertAlmostEqual(
            bm.score_vo2_max(51.3, "F", 27)["percentile"], 90.0, delta=0.1
        )

        res_missing = bm.score_vo2_max(52.4, "M", None)
        self.assertEqual(res_missing["status"], "missing_profile")
        self.assertEqual(res_missing["missing_fields"], ["age"])

    def test_lift_rows_expose_the_curve_behind_each_percentile(self):
        res = bm.score_lift(
            "bench", 100.0, 80.0, "M", age=27, baseline="openpowerlifting"
        )
        probs = bm.load_benchmarks()["quantile_probs"]
        self.assertEqual(len(res["reference_scores"]), len(probs))
        self.assertEqual(
            bm.interpolate_percentile(
                100.0 / 80.0 ** (2 / 3), res["reference_scores"], probs
            ),
            res["percentile"],
        )

    def test_non_sbd_openpl_baseline_discloses_trained_fallback(self):
        res = bm.score_lift(
            "pull_up", 100.0, 80.0, "M", age=27, baseline="openpowerlifting"
        )
        self.assertEqual(res["baseline_requested"], "openpowerlifting")
        self.assertEqual(res["baseline_used"], "trained")

    def test_evaluate_strength_benchmarks_end_to_end(self):
        now = datetime(2026, 12, 24, 18, 0, tzinfo=UTC)
        sets = [
            {
                "exercise_id": "ex_barbell_squat",
                "exercise_title": "Squat (Barbell)",
                "weight_kg": 130.0,
                "reps": 5,
                "rpe": 8.0,
                "set_type": "normal",
                "performed_at": now - timedelta(days=3),
            },
            {
                "exercise_id": "ex_bench_press",
                "exercise_title": "Bench Press (Barbell)",
                "weight_kg": 95.0,
                "reps": 5,
                "rpe": 8.0,
                "set_type": "normal",
                "performed_at": now - timedelta(days=2),
            },
            {
                "exercise_id": "ex_barbell_deadlift",
                "exercise_title": "Deadlift (Barbell)",
                "weight_kg": 165.0,
                "reps": 5,
                "rpe": 8.5,
                "set_type": "normal",
                "performed_at": now - timedelta(days=4),
            },
            {
                "exercise_id": "ex_pull_up",
                "exercise_title": "Pull Up",
                "weight_kg": 10.0,
                "reps": 8,
                "rpe": 8.0,
                "set_type": "normal",
                "performed_at": now - timedelta(days=2),
            },
        ]
        sr = sa.analyze_strength(sets, as_of=now, fallback_bw_kg=82.0)
        ev = bm.evaluate_strength_benchmarks(
            sr, bw_kg=82.0, sex="M", dob="1999-06-15", baseline="trained", as_of=now
        )
        self.assertEqual(ev["status"], "ok")
        self.assertEqual(ev["profile"]["age"], 27)
        self.assertEqual(ev["dots"]["status"], "ok")
        self.assertIsNotNone(ev["composite_percentile"])
        self.assertIsNotNone(ev["axis_scores"]["chest"]["current_strength_score"])
        self.assertIsNotNone(ev["axis_scores"]["back"]["current_strength_score"])

    def test_missing_dob_hides_percentiles_but_keeps_raw_strength(self):
        now = datetime(2026, 12, 24, 18, 0, tzinfo=UTC)
        sets = [
            {
                "exercise_id": eid,
                "exercise_title": title,
                "weight_kg": kg,
                "reps": 5,
                "rpe": 8.0,
                "set_type": "normal",
                "performed_at": now - timedelta(days=3),
            }
            for eid, title, kg in (
                ("ex_barbell_squat", "Squat (Barbell)", 130.0),
                ("ex_bench_press", "Bench Press (Barbell)", 95.0),
                ("ex_barbell_deadlift", "Deadlift (Barbell)", 165.0),
            )
        ]
        sr = sa.analyze_strength(sets, as_of=now, fallback_bw_kg=82.0)
        ev = bm.evaluate_strength_benchmarks(
            sr, bw_kg=82.0, sex="M", dob=None, baseline="trained", as_of=now
        )
        self.assertEqual(ev["status"], "missing_profile")
        self.assertEqual(ev["missing_fields"], ["age"])
        self.assertIsNone(ev["composite_percentile"])
        self.assertIsNone(ev["composite_tier"])
        self.assertEqual(len(ev["lifts"]), 3)
        for row in ev["lifts"]:
            self.assertIsNotNone(row["selected_e1rm_kg"])
            self.assertIsNone(row["percentile"])
            self.assertIsNone(row["tier"])
        self.assertIsNotNone(ev["dots"]["dots"])
        self.assertIsNone(ev["dots"]["openpowerlifting_percentile"])
        for axis in ev["axis_scores"].values():
            self.assertIsNone(axis["current_strength_score"])
            self.assertIsNone(axis["ghost_60d_score"])

    def test_meet_baseline_never_mixes_in_trained_fallback_percentiles(self):
        now = datetime(2026, 12, 24, 18, 0, tzinfo=UTC)

        def work_set(eid, title, kg):
            return {
                "exercise_id": eid,
                "exercise_title": title,
                "weight_kg": kg,
                "reps": 5,
                "rpe": 8.0,
                "set_type": "normal",
                "performed_at": now - timedelta(days=3),
            }

        sets = [
            work_set("ex_barbell_deadlift", "Deadlift (Barbell)", 150.0),
            work_set("ex_barbell_rdl", "Romanian Deadlift (Barbell)", 140.0),
            work_set("ex_pull_up", "Pull Up", 10.0),
        ]
        sr = sa.analyze_strength(sets, as_of=now, fallback_bw_kg=82.0)
        ev = bm.evaluate_strength_benchmarks(
            sr, bw_kg=82.0, sex="M", age=27, baseline="openpowerlifting", as_of=now
        )
        rows = {r["anchor"]: r for r in ev["lifts"]}
        self.assertEqual(len(rows), 3)
        self.assertEqual(ev["composite_percentile"], rows["deadlift"]["percentile"])
        posterior = ev["axis_scores"]["posterior"]
        self.assertEqual(
            posterior["current_strength_score"], rows["deadlift"]["percentile"]
        )
        self.assertEqual(posterior["strength_baseline"], "openpowerlifting")
        self.assertEqual(ev["axis_scores"]["back"]["strength_baseline"], "trained")


if __name__ == "__main__":
    unittest.main()
