"""SyncService behavior that needs no database.

The repositories wrap a MagicMock, so nothing here can reach PostgreSQL.
"""

import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from trainer.sync_service import SyncService


class SyncServiceTests(unittest.TestCase):
    def setUp(self):
        self.service = SyncService(MagicMock())

    def test_timeout_ceiling_returns_a_structured_report(self):
        def slow_sync(*args, **kwargs):
            time.sleep(1.0)
            return {"status": "completed"}

        with patch.object(self.service, "sync_athlete", side_effect=slow_sync):
            report = self.service.sync_with_timeout(
                athlete_id="t", timeout_seconds=0.2, trigger_type="conversation"
            )
        self.assertEqual(report["status"], "timeout")
        self.assertIn("ceiling", report["message"])

    def test_csv_parsers_read_workouts_sleep_stages_and_daily_metrics(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp = Path(tmp_dir)
            workouts = tmp / "daily_workouts.csv"
            workouts.write_text(
                "workout_id,workout_type,start_date,end_date,duration_min,"
                "distance_miles,active_kcal,avg_heart_rate_bpm,avg_power_watts,"
                "avg_cadence_spm,ground_contact_time_ms,vertical_oscillation_cm,"
                "stride_length_m,elevation_gain_ft,hr_recovery_1min_bpm\n"
                "test-w-1,Running,2026-10-15T15:00:00Z,2026-10-15T15:45:00Z,"
                "45.0,5.0,550.0,150.0,,,,,,,150.0,\n"
            )
            sleep = tmp / "daily_sleep_raw.csv"
            sleep.write_text(
                "record_id,start_date,end_date,duration_hours,stage\n"
                "s-1,2026-10-15T06:00:00Z,2026-10-15T14:00:00Z,8.0,InBed\n"
                "s-2,2026-10-15T06:30:00Z,2026-10-15T08:00:00Z,1.5,Deep\n"
                "s-3,2026-10-15T08:00:00Z,2026-10-15T10:00:00Z,2.0,REM\n"
                "s-4,2026-10-15T10:00:00Z,2026-10-15T13:30:00Z,3.5,Core\n"
                "s-5,2026-10-15T13:30:00Z,2026-10-15T14:00:00Z,0.5,Awake\n"
            )
            daily = tmp / "daily_metrics.csv"
            daily.write_text(
                "date,step_count,active_energy_kcal,resting_hr_bpm,hrv_sdnn_ms,"
                "vo2_max,walking_hr_bpm,wrist_temp_f,sleeping_resp_rate_bpm,"
                "walking_asymmetry_pct,oxygen_saturation_pct\n"
                "2026-10-15,8500,650.0,52.0,68.5,51.0,90.0,,14.5,0.0,\n"
            )

            items = self.service._parse_workouts_csv(workouts)
            self.assertEqual(len(items), 1)
            self.assertEqual(items[0]["external_id"], "test-w-1")
            self.assertAlmostEqual(items[0]["distance_meters"], 8046.72, delta=1.0)
            # Exports without effort columns stay None, never 0.
            self.assertIsNone(items[0]["effort_score_estimated"])
            self.assertIsNone(items[0]["effort_score_user"])

            nights = self.service._parse_sleep_csv(
                sleep, athlete_tz="America/Los_Angeles"
            )
            night = nights["2026-10-15"]
            self.assertEqual(night["total_sleep_hours"], 7.0)  # Deep + REM + Core
            self.assertEqual(night["deep_hours"], 1.5)
            self.assertEqual(night["rem_hours"], 2.0)
            self.assertEqual(night["sleep_efficiency_pct"], 87.5)  # 7 of 8 in bed

            metrics = self.service._parse_daily_metrics_csv(daily, nights)
            self.assertEqual(len(metrics), 1)
            day = metrics[0]
            self.assertEqual(day["date"], "2026-10-15")
            self.assertEqual(day["step_count"], 8500)
            self.assertEqual(day["sleep_hours"], 7.0)
            self.assertEqual(day["sleep_deep_hours"], 1.5)
            self.assertEqual(day["sleep_rem_hours"], 2.0)
            self.assertEqual(day["sleep_efficiency_pct"], 87.5)

    def test_effort_scores_parse_separately_and_blank_or_invalid_is_none(self):
        """Apple's estimate and the athlete's Watch rating stay apart; blank, 0 or
        out-of-range values mean no score."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            workouts = Path(tmp_dir) / "daily_workouts.csv"
            workouts.write_text(
                "workout_id,workout_type,start_date,end_date,duration_min,"
                "distance_miles,active_kcal,avg_heart_rate_bpm,avg_power_watts,"
                "avg_cadence_spm,ground_contact_time_ms,vertical_oscillation_cm,"
                "stride_length_m,elevation_gain_ft,hr_recovery_1min_bpm,"
                "effort_score_estimated,effort_score_user\r\n"
                "run-scored,Running,2026-11-26T22:30:00Z,2026-11-26T23:05:00Z,"
                "35.2,3.4,300.0,153.2,,,,,,,,6.0,\r\n"
                "run-rated,Running,2026-11-24T03:02:00Z,2026-11-24T03:32:00Z,"
                "30.1,2.9,250.0,141.5,,,,,,,,5.0,7.0\r\n"
                "lift-none,Strength Training,2026-11-25T17:00:00Z,2026-11-25T17:38:00Z,"
                "38.0,0.0,200.0,110.0,,,,,,,,,\r\n"
                "bad-values,Running,2026-11-22T13:00:00Z,2026-11-22T13:17:00Z,"
                "17.0,1.5,150.0,130.0,,,,,,,,0.0,11.0\r\n"
            )
            items = {
                w["external_id"]: w for w in self.service._parse_workouts_csv(workouts)
            }
        self.assertEqual(items["run-scored"]["effort_score_estimated"], 6.0)
        self.assertIsNone(items["run-scored"]["effort_score_user"])
        self.assertEqual(items["run-rated"]["effort_score_estimated"], 5.0)
        self.assertEqual(items["run-rated"]["effort_score_user"], 7.0)
        for external_id in ("lift-none", "bad-values"):
            self.assertIsNone(items[external_id]["effort_score_estimated"])
            self.assertIsNone(items[external_id]["effort_score_user"])


if __name__ == "__main__":
    unittest.main()
