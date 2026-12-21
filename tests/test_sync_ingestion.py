"""Offline regression tests for Apple Health and Hevy import failure reporting.

These tests use temporary exports and mocked repositories, not a live database.
"""

from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from trainer.sync_service import SyncService


class TestAppleHealthImport(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.source = Path(self.temp.name)
        self.service = SyncService.__new__(SyncService)
        for name in (
            "sync_run_repo",
            "source_repo",
            "athlete_repo",
            "workout_repo",
            "metrics_repo",
        ):
            setattr(self.service, name, MagicMock())
        self.service.sync_run_repo.start_sync_run.return_value = 17
        self.service.athlete_repo.get_athlete.return_value = {
            "home_tz": "America/Los_Angeles"
        }
        self.service.workout_repo.upsert_workouts.return_value = (1, 0)
        self.service.metrics_repo.upsert_daily_metrics.return_value = 1
        self.enterContext(patch("trainer.sync_service.logger"))
        self.write_exports()

    def write_exports(self, empty=False):
        exports = {
            "daily_workouts.csv": (
                "workout_id,workout_type,start_date,end_date,duration_min,distance_miles\n",
                "run-1,Running,2026-10-15T15:00:00Z,2026-10-15T15:45:00Z,45,5\n",
            ),
            "daily_sleep_raw.csv": (
                "start_date,end_date,duration_hours,stage\n",
                "2026-10-15T06:00:00Z,2026-10-15T14:00:00Z,8,Core\n",
            ),
            "daily_metrics.csv": ("date,step_count\n", "2026-10-15,8500\n"),
        }
        for name, (header, row) in exports.items():
            (self.source / name).write_text(header + ("" if empty else row))

    def assert_failed_without_import(self, result):
        self.assertEqual(result["status"], "failed")
        self.service.workout_repo.upsert_workouts.assert_not_called()
        self.service.metrics_repo.upsert_daily_metrics.assert_not_called()
        self.service.source_repo.update_last_success.assert_not_called()
        self.assertEqual(
            self.service.sync_run_repo.finish_sync_run.call_args.kwargs["status"],
            "failed",
        )

    def test_missing_source_dir_fails_without_writes(self):
        result = self.service.sync_apple_health("alex")
        self.assert_failed_without_import(result)
        self.assertIn("source_dir", result["error"])

    def test_missing_files_fail_before_any_repository_writes(self):
        for name in ("daily_workouts.csv", "daily_sleep_raw.csv", "daily_metrics.csv"):
            with self.subTest(missing=name):
                self.write_exports()
                (self.source / name).unlink()
                result = self.service.sync_apple_health("alex", source_dir=self.source)
                self.assert_failed_without_import(result)
                self.assertIn(name, result["error"])

    def test_empty_or_wrong_header_is_not_a_successful_import(self):
        for content in ("", "wrong,columns\n1,2\n"):
            with self.subTest(content=content):
                (self.source / "daily_metrics.csv").write_text(content)
                result = self.service.sync_apple_health("alex", source_dir=self.source)
                self.assert_failed_without_import(result)
                self.assertIn("daily_metrics.csv", result["error"])

    def test_local_export_imports_expected_workout(self):
        result = self.service.sync_apple_health("alex", source_dir=self.source)
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["workouts_new"], 1)
        workout = self.service.workout_repo.upsert_workouts.call_args.args[2][0]
        self.assertEqual(workout["external_id"], "run-1")
        self.assertAlmostEqual(workout["distance_meters"], 8046.72, places=2)
        self.service.source_repo.update_last_success.assert_called_once_with(
            "alex", "apple_health"
        )

    def test_header_only_export_can_represent_no_activity(self):
        self.write_exports(empty=True)
        self.service.workout_repo.upsert_workouts.return_value = (0, 0)
        self.service.metrics_repo.upsert_daily_metrics.return_value = 0
        result = self.service.sync_apple_health("alex", source_dir=self.source)
        self.assertEqual(result["status"], "completed")
        self.service.workout_repo.upsert_workouts.assert_called_once_with(
            "alex", "apple_health", []
        )
        self.service.source_repo.update_last_success.assert_called_once()

    def test_database_failure_does_not_advance_success_marker(self):
        self.service.metrics_repo.upsert_daily_metrics.side_effect = RuntimeError(
            "database unavailable"
        )
        result = self.service.sync_apple_health("alex", source_dir=self.source)
        self.assertEqual(result["status"], "failed")
        self.service.source_repo.update_last_success.assert_not_called()
        self.assertEqual(
            self.service.sync_run_repo.finish_sync_run.call_args.kwargs["status"],
            "failed",
        )


class TestHevyHistoryImport(unittest.TestCase):
    def setUp(self):
        from tests.test_workout_history import workout

        self.raw = workout()
        self.service = SyncService.__new__(SyncService)
        for name in (
            "sync_run_repo",
            "source_repo",
            "workout_repo",
            "lift_repo",
        ):
            setattr(self.service, name, MagicMock())
        self.service.lift_repo.replace_workout_sets.return_value = (3, 0)
        self.bridge_class = self.enterContext(patch("trainer.hevy_bridge.HevyBridge"))
        self.bridge = self.bridge_class.return_value
        self.bridge.is_configured.return_value = True
        self.enterContext(patch("trainer.sync_service.logger"))

    def test_unchanged_latest_cursor_does_not_hide_edited_sets(self):
        self.service.source_repo.get_connection.return_value = {
            "metadata": {"last_hevy_workout_id": "w1"}
        }
        self.bridge.get_workouts.side_effect = [[self.raw], []]
        result = self.service.sync_hevy("alex", force=True)
        self.assertEqual(result["status"], "completed")
        payload = self.service.lift_repo.replace_workout_sets.call_args.args[3]
        self.assertEqual(len(payload), 3)
        self.assertEqual(payload[0]["set_type"], "warmup")
        self.assertEqual(len({s["external_id"] for s in payload}), 3)
        header = self.service.workout_repo.upsert_workouts.call_args.args[2][0]
        self.assertEqual(header["duration_min"], 30)

    def test_failed_second_page_does_not_import_partial_history_or_advance_cursor(self):
        self.bridge.get_workouts.side_effect = [
            [self.raw],
            RuntimeError("Page two unavailable"),
        ]
        result = self.service.sync_hevy("alex", force=True)
        self.assertEqual(result["status"], "failed")
        self.service.workout_repo.upsert_workouts.assert_not_called()
        self.service.lift_repo.replace_workout_sets.assert_not_called()
        self.service.source_repo.update_last_success.assert_not_called()
        self.service.source_repo.upsert_connection.assert_not_called()

    def test_invalid_duration_does_not_fabricate_a_completed_workout(self):
        self.raw["end_time"] = "invalid"
        self.bridge.get_workouts.side_effect = [[self.raw], []]
        result = self.service.sync_hevy("alex", force=True)
        self.assertEqual(result["status"], "failed")
        self.service.workout_repo.upsert_workouts.assert_not_called()
        self.service.source_repo.update_last_success.assert_not_called()


if __name__ == "__main__":
    unittest.main()
