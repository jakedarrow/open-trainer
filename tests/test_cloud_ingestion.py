import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from trainer.cloud_ingestion import (
    ExportError,
    run_ingestion,
    validate_exports,
)


class TestCloudIngestion(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.now = datetime(2026, 10, 18, 20, tzinfo=timezone.utc)
        self.write_exports()

    def write_exports(self):
        for name, text in {
            "daily_workouts.csv": "workout_id,workout_type,start_date,end_date,duration_min,distance_miles\nw1,Running,2026-10-17T15:00:00Z,2026-10-17T15:30:00Z,30,3\n",
            "daily_sleep_raw.csv": "record_id,start_date,end_date,duration_hours,stage\ns1,2026-10-17T06:00:00Z,2026-10-17T14:00:00Z,8,Core\n",
            "daily_metrics.csv": "date,step_count\n2026-10-17,8000\n",
        }.items():
            (self.root / name).write_text(text)

    def test_valid_batch_and_no_workout_day(self):
        validate_exports(self.root, self.now)
        (self.root / "daily_workouts.csv").write_text(
            "workout_id,workout_type,start_date,duration_min\n"
        )
        validate_exports(self.root, self.now)

    def test_optional_ring_columns_are_validated_without_breaking_old_exports(self):
        from trainer.activity_rings import RING_COLUMNS

        path = self.root / "daily_metrics.csv"
        header = "date,step_count," + ",".join(RING_COLUMNS) + "\n"
        path.write_text(header + "2026-10-17,8000,420,400,25,20,7,6,0\n")
        validate_exports(self.root, self.now)
        path.write_text(header + "2026-10-17,8000,,,,,,,\n")
        validate_exports(self.root, self.now)
        for value in ("nan", "inf", "-1"):
            path.write_text(header + f"2026-10-17,8000,{value},400,25,20,7,6,0\n")
            with self.assertRaises(ExportError):
                validate_exports(self.root, self.now)
        path.write_text(header + "2026-10-17,8000,420,400,25,20,7,6,2\n")
        with self.assertRaises(ExportError):
            validate_exports(self.root, self.now)

    def test_nz_local_day_is_valid_without_accepting_a_future_local_day(self):
        path = self.root / "daily_metrics.csv"
        path.write_text("date,step_count,time_zone\n2026-10-19,8000,Pacific/Auckland\n")
        validate_exports(self.root, self.now)
        for row in (
            "2026-10-20,8000,Pacific/Auckland",
            "2026-10-19,8000,America/Los_Angeles",
            "2026-10-19,8000,Invalid/Zone",
        ):
            path.write_text("date,step_count,time_zone\n" + row + "\n")
            with self.subTest(row=row), self.assertRaises(ExportError):
                validate_exports(self.root, self.now)

    def test_old_reuploaded_data_is_rejected(self):
        (self.root / "daily_metrics.csv").write_text(
            "date,step_count\n2026-10-10,8000\n"
        )
        with self.assertRaises(ExportError):
            validate_exports(self.root, self.now)

    def test_invalid_or_duplicate_rows_are_rejected(self):
        path = self.root / "daily_workouts.csv"
        header, row = path.read_text().splitlines()
        for broken in (
            row.replace("w1,", ","),
            row.replace(",30,", ",nan,"),
            row.replace("2026-10-17T15:00:00Z", "bad-date"),
            row + "\n" + row,
            row + ",extra-column",
        ):
            with self.subTest(row=broken):
                path.write_text(header + "\n" + broken + "\n")
                with self.assertRaises(ExportError):
                    validate_exports(self.root, self.now)

    def test_hevy_failure_fails_job_and_hides_private_errors(self):
        service = MagicMock()
        service.sync_hevy.return_value = {
            "status": "failed",
            "rows_new": 0,
            "cursor": "private-id",
            "error": "secret-token",
        }
        cursor = service.db.get_cursor.return_value.__enter__.return_value
        cursor.fetchone.return_value = {"latest": datetime.now(timezone.utc)}
        result = run_ingestion(service, athlete="alex")
        self.assertEqual(result["status"], "failed")
        service.sync_hevy.assert_called_once()
        self.assertNotIn("private-id", json.dumps(result))
        self.assertNotIn("secret-token", json.dumps(result))

    def test_direct_transport_reports_stale_phone_uploads_without_failing_runner(self):
        service = MagicMock()
        service.sync_hevy.return_value = {"status": "completed", "rows_new": 3}
        cursor = service.db.get_cursor.return_value.__enter__.return_value
        for latest, expected_apple in (
            (datetime.now(timezone.utc), "completed"),
            (datetime.now(timezone.utc) - timedelta(days=3), "stale"),
            (None, "stale"),
        ):
            cursor.fetchone.return_value = {"latest": latest}
            result = run_ingestion(service, athlete="alex")
            self.assertEqual(
                result["sources"]["apple_health"]["status"], expected_apple
            )
            # Runner completed Hevy cleanly; HealthKit freshness alerts belong to sync_alerts.
            self.assertEqual(result["status"], "completed")

    def test_unsupported_transport_raises_export_error(self):
        service = MagicMock()
        with (
            patch.dict("os.environ", {"APPLE_HEALTH_TRANSPORT": "drive"}),
            self.assertRaises(ExportError),
        ):
            run_ingestion(service, athlete="alex")


if __name__ == "__main__":
    unittest.main()
