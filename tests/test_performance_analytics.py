"""Unit tests for unified load (sRPE + EWMA ACWR), aerobic efficiency, recovery band & BW x protein (M3)."""

from datetime import date, datetime, timedelta, timezone
import unittest

from trainer import performance_analytics as pa

UTC = timezone.utc


def make_workout(
    day: date,
    *,
    workout_type: str = "Running",
    source: str = "apple_health",
    external_id: str | None = None,
    duration_min: float = 40.0,
    distance_meters: float | None = None,
    avg_hr: float | None = None,
    effort_user: float | None = None,
    effort_est: float | None = None,
    hour: int = 15,
) -> dict:
    start = datetime(day.year, day.month, day.day, hour, 0, tzinfo=UTC)
    end = start + timedelta(minutes=duration_min)
    return {
        "source": source,
        "external_id": external_id
        or f"{source}-{day.isoformat()}-{workout_type}-{hour}",
        "workout_type": workout_type,
        "start_time": start,
        "end_time": end,
        "duration_min": duration_min,
        "distance_meters": distance_meters,
        "avg_heart_rate_bpm": avg_hr,
        "effort_score_user": effort_user,
        "effort_score_estimated": effort_est,
    }


class PerformanceAnalyticsTests(unittest.TestCase):
    def setUp(self):
        self.today = date(2026, 12, 24)

    def test_cross_discipline_srpe_parity(self):
        d = self.today - timedelta(days=1)
        lift = make_workout(
            d,
            workout_type="Traditional Strength Training",
            source="opentrainer",
            duration_min=50.0,
            effort_user=7.0,
            hour=14,
        )
        run = make_workout(
            d,
            workout_type="Running",
            source="apple_health",
            duration_min=35.0,
            effort_user=10.0,
            hour=18,
        )
        res = pa.compute_load_and_acwr(
            [lift, run], today=self.today, window_days=7, zone_name="UTC"
        )
        row = next(r for r in res["daily"] if r["date"] == d.isoformat())
        self.assertEqual(row["lift_au"], 350.0)
        self.assertEqual(row["run_au"], 350.0)
        self.assertEqual(row["total_au"], 700.0)

    def test_effort_source_hierarchy_and_imputed_disclosure(self):
        d = self.today - timedelta(days=1)
        w1 = make_workout(d, effort_user=8.0, effort_est=6.0, external_id="w1")
        self.assertEqual(
            pa.resolve_session_effort(w1, checkin_effort=5.0),
            (8.0, "watch_user", False),
        )
        w2 = make_workout(d, effort_user=None, effort_est=6.0, external_id="w2")
        self.assertEqual(
            pa.resolve_session_effort(w2, checkin_effort=7.5),
            (7.5, "checkin_reply", False),
        )
        self.assertEqual(
            pa.resolve_session_effort(w2, checkin_effort=None),
            (6.0, "watch_estimated", False),
        )
        w3 = make_workout(
            d,
            workout_type="Traditional Strength Training",
            effort_user=None,
            effort_est=None,
            external_id="w3",
        )
        val, src, imputed = pa.resolve_session_effort(w3, checkin_effort=None)
        self.assertEqual(val, 6.5)
        self.assertEqual(src, "imputed_modality")
        self.assertTrue(imputed)

    def test_deduplicates_overlapping_opentrainer_and_apple_health_lift(self):
        d = self.today - timedelta(days=1)
        ot = make_workout(
            d,
            workout_type="Traditional Strength Training",
            source="opentrainer",
            external_id="ot1",
            duration_min=50.0,
            effort_user=None,
            hour=15,
        )
        ah = make_workout(
            d,
            workout_type="Traditional Strength Training",
            source="apple_health",
            external_id="ah1",
            duration_min=52.0,
            effort_user=8.0,
            hour=15,
        )
        res = pa.compute_load_and_acwr(
            [ot, ah], today=self.today, window_days=7, zone_name="UTC"
        )
        row = next(r for r in res["daily"] if r["date"] == d.isoformat())
        # Should merge (not double-count to 800+) and inherit Watch effort_user=8.0 on 50 min = 400 AU
        self.assertEqual(row["lift_au"], 400.0)
        self.assertEqual(res["effort_coverage"]["reported_sessions"], 1)
        self.assertEqual(res["effort_coverage"]["imputed_sessions"], 0)

    def test_ewma_mathematical_precision_against_hand_computed_35_days(self):
        # 35 days: 28 days steady 300 AU, then 7 days spike to 600 AU
        start = self.today - timedelta(days=34)
        workouts = []
        loads = []
        for i in range(35):
            d = start + timedelta(days=i)
            au = 300.0 if i < 28 else 600.0
            loads.append(au)
            workouts.append(make_workout(d, duration_min=au / 6.0, effort_user=6.0))

        # Hand compute EWMA
        la = 2.0 / 8.0
        lc = 2.0 / 29.0
        a = c = loads[0]
        for x in loads[1:]:
            a = x * la + a * (1.0 - la)
            c = x * lc + c * (1.0 - lc)
        expected_acwr = a / c

        res = pa.compute_load_and_acwr(
            workouts, today=self.today, window_days=35, zone_name="UTC"
        )
        self.assertEqual(res["status"], "ok")
        self.assertAlmostEqual(res["current"]["acute_load"], a, delta=0.05)
        self.assertAlmostEqual(res["current"]["chronic_load"], c, delta=0.05)
        self.assertAlmostEqual(res["current"]["acwr"], expected_acwr, delta=0.005)
        self.assertEqual(res["current"]["zone"], "caution")  # ~1.43

    def test_under_21_days_returns_calibrating_never_spike(self):
        # 14 days with huge final spike must still be calibrating
        start = self.today - timedelta(days=13)
        workouts = [
            make_workout(
                start + timedelta(days=i),
                duration_min=20.0 if i < 12 else 180.0,
                effort_user=8.0,
            )
            for i in range(14)
        ]
        res = pa.compute_load_and_acwr(
            workouts, today=self.today, window_days=30, zone_name="UTC"
        )
        self.assertEqual(res["status"], "calibrating")
        self.assertEqual(res["current"]["zone"], "calibrating")
        self.assertIsNone(res["current"]["acwr"])

    def test_zero_load_rest_days_decay_acute_into_detraining(self):
        start = self.today - timedelta(days=35)
        # Train heavily for 25 days, then 10 straight rest days
        workouts = [
            make_workout(start + timedelta(days=i), duration_min=60.0, effort_user=7.0)
            for i in range(25)
        ]
        res = pa.compute_load_and_acwr(
            workouts, today=self.today, window_days=35, zone_name="UTC"
        )
        self.assertEqual(res["current"]["zone"], "detraining")
        self.assertLess(res["current"]["acwr"], 0.80)

    def test_empty_workouts_resilient(self):
        res = pa.compute_load_and_acwr(
            [], today=self.today, window_days=90, zone_name="UTC"
        )
        self.assertEqual(res["status"], "calibrating")
        self.assertEqual(res["daily"], [])

    def test_aerobic_efficiency_directionality_and_exact_improvement(self):
        r1 = make_workout(
            self.today - timedelta(days=45),
            duration_min=30.0,
            distance_meters=5000.0,
            avg_hr=155.0,
        )
        r2 = make_workout(
            self.today - timedelta(days=10),
            duration_min=30.0,
            distance_meters=5000.0,
            avg_hr=140.0,
        )
        r3 = make_workout(
            self.today - timedelta(days=5),
            duration_min=30.0,
            distance_meters=5000.0,
            avg_hr=140.0,
        )
        res = pa.compute_aerobic_efficiency(
            [r1, r2, r3], today=self.today, window_days=90, zone_name="UTC"
        )
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["qualifying_runs"], 3)
        e_old = res["runs"][0]["efficiency"]
        e_new = res["runs"][1]["efficiency"]
        self.assertGreater(e_new, e_old)
        # (155/140 - 1) = +10.71%
        self.assertAlmostEqual(res["delta_30d_pct"], 10.7, delta=0.2)

    def test_aerobic_efficiency_excludes_short_missing_hr_or_lifts(self):
        d = self.today - timedelta(days=3)
        short_run = make_workout(
            d, duration_min=8.0, distance_meters=1200.0, avg_hr=145.0, hour=10
        )
        no_hr_run = make_workout(
            d, duration_min=30.0, distance_meters=5000.0, avg_hr=None, hour=12
        )
        bad_hr_run = make_workout(
            d, duration_min=30.0, distance_meters=5000.0, avg_hr=75.0, hour=14
        )
        lift = make_workout(
            d,
            workout_type="Traditional Strength Training",
            duration_min=45.0,
            distance_meters=None,
            avg_hr=125.0,
            hour=16,
        )
        valid = make_workout(
            d, duration_min=30.0, distance_meters=5000.0, avg_hr=148.0, hour=18
        )
        res = pa.compute_aerobic_efficiency(
            [short_run, no_hr_run, bad_hr_run, lift, valid],
            today=self.today,
            window_days=30,
            zone_name="UTC",
        )
        self.assertEqual(res["qualifying_runs"], 1)
        self.assertEqual(res["status"], "insufficient_data")

    def test_personal_recovery_z_score_scales_to_individual_baseline(self):
        # Athlete A: 30 days alternating 40/50 ms (mean 45, sd ~5.09), last 7d at 38 ms -> z ~ -1.4
        rows_a = []
        for i in range(37, 0, -1):
            d = self.today - timedelta(days=i)
            val = 40.0 if i % 2 == 0 else 50.0
            rows_a.append(
                {
                    "date": d,
                    "hrv_sdnn_ms": val,
                    "resting_hr_bpm": 52.0,
                    "sleep_hours": 7.5,
                }
            )
        for i in range(7):
            d = self.today - timedelta(days=i)
            rows_a.append(
                {
                    "date": d,
                    "hrv_sdnn_ms": 38.0,
                    "resting_hr_bpm": 56.0,
                    "sleep_hours": 6.5,
                }
            )
        # Deduplicate by date keeping latest
        dedup_a = list({r["date"]: r for r in rows_a}.values())
        res_a = pa.compute_recovery_band(
            dedup_a, today=self.today, window_days=14, acwr_zone="spike"
        )
        self.assertTrue(res_a["latest"]["hrv_depressed"])
        self.assertTrue(res_a["latest"]["fatigue_flag"])
        self.assertLessEqual(res_a["latest"]["hrv_z"], -1.0)

        # Athlete B: 30 days alternating 70/90 ms (mean 80, sd ~10.17), last 7d at 66 ms -> z ~ -1.4
        rows_b = []
        for i in range(37, 0, -1):
            d = self.today - timedelta(days=i)
            val = 70.0 if i % 2 == 0 else 90.0
            rows_b.append(
                {
                    "date": d,
                    "hrv_sdnn_ms": val,
                    "resting_hr_bpm": 48.0,
                    "sleep_hours": 8.0,
                }
            )
        for i in range(7):
            d = self.today - timedelta(days=i)
            rows_b.append(
                {
                    "date": d,
                    "hrv_sdnn_ms": 66.0,
                    "resting_hr_bpm": 48.0,
                    "sleep_hours": 8.0,
                }
            )
        dedup_b = list({r["date"]: r for r in rows_b}.values())
        res_b = pa.compute_recovery_band(
            dedup_b, today=self.today, window_days=14, acwr_zone="optimal"
        )
        self.assertTrue(res_b["latest"]["hrv_depressed"])
        self.assertFalse(
            res_b["latest"]["fatigue_flag"]
        )  # optimal load -> no spike+depressed flag
        self.assertAlmostEqual(
            res_a["latest"]["hrv_z"], res_b["latest"]["hrv_z"], delta=0.1
        )

    def test_recovery_band_extracts_latest_vo2_max_and_skips_nulls(self):
        rows = [
            {
                "date": self.today - timedelta(days=20),
                "hrv_sdnn_ms": None,
                "resting_hr_bpm": 0,
                "vo2_max": 51.2,
            },
            {
                "date": self.today - timedelta(days=2),
                "hrv_sdnn_ms": 62.0,
                "resting_hr_bpm": 50.0,
                "vo2_max": 53.4,
            },
            {
                "date": self.today,
                "hrv_sdnn_ms": 64.0,
                "resting_hr_bpm": 49.0,
                "vo2_max": None,
            },
        ]
        res = pa.compute_recovery_band(rows, today=self.today, window_days=30)
        self.assertEqual(res["latest"]["vo2_max"], 53.4)
        self.assertEqual(
            res["latest"]["vo2_max_date"], (self.today - timedelta(days=2)).isoformat()
        )

    def test_recovery_empty_resilient(self):
        res = pa.compute_recovery_band([], today=self.today, window_days=30)
        self.assertEqual(res["status"], "insufficient_data")
        self.assertIsNone(res["latest"]["hrv_7d_ms"])

    def test_body_nutrition_weekly_series_reuses_bodyweight_and_protein_math(self):
        # 4 weeks of weigh-ins (~180 lb -> target ~145 g protein) + logged days
        weights = {}
        food = {}
        start = self.today - timedelta(days=27)
        for i in range(28):
            d = start + timedelta(days=i)
            weights[d] = 180.0 + i * 0.04
            if i >= 14:
                # Hit target cleanly: best 180g with 0.10 tolerance -> low 162g >= 145g
                food[d] = [{"nutrients": {"protein_g": 180.0}, "tolerance": 0.10}]
            elif i >= 7:
                # Short: best 110g -> low 99g < 145g
                food[d] = [{"nutrients": {"protein_g": 110.0}, "tolerance": 0.10}]
        res = pa.compute_body_nutrition_series(
            weights, food, today=self.today, window_days=28
        )
        self.assertEqual(res["status"], "ok")
        self.assertGreaterEqual(len(res["weeks"]), 4)
        self.assertEqual(res["weeks"][-1]["protein_status"], "cleared")
        self.assertIn("short", [w["protein_status"] for w in res["weeks"]])
        self.assertIn("unlogged", [w["protein_status"] for w in res["weeks"]])

    def test_body_nutrition_empty_resilient(self):
        res = pa.compute_body_nutrition_series({}, {}, today=self.today, window_days=30)
        self.assertEqual(res["status"], "insufficient_data")
        self.assertEqual(res["weeks"], [])


if __name__ == "__main__":
    unittest.main()
