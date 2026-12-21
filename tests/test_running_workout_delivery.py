from copy import deepcopy
import unittest
from uuid import uuid4
from unittest.mock import MagicMock, patch
from trainer.running_workout_delivery import (
    read_running_workouts,
    validate_document,
    RunningPlanError,
)
from tests.test_health_upload import request, TOKEN_HASH
from trainer.server import create_app


def fixture():
    document = {
        "version": 1,
        "approval_id": "approved-test",
        "week_start": "2026-10-26",
        "week_end": "2026-11-01",
        "workouts": [
            {
                "id": str(uuid4()),
                "title": "Walk/jog",
                "scheduled_at": "2026-10-31T10:00:00-05:00",
                "timezone": "America/Chicago",
                "warmup_seconds": 300,
                "cooldown_seconds": 300,
                "intervals": [
                    {"work_seconds": 90, "recovery_seconds": 60, "repetitions": 6}
                ],
                "instructions": "Conversational effort",
                "condition": "Only if previous session and next morning were symptom-free.",
            }
        ],
    }
    approval = {
        "status": "approved",
        "approval_id": "approved-test",
        "plan": {"target_start": "2026-10-26", "target_end": "2026-11-01"},
        "implementation_state": {"watch_running_workouts": document},
    }
    return document, approval


class DeliveryTests(unittest.TestCase):
    def test_contract_preserves_timing_timezone_and_condition(self):
        document, approval = fixture()
        self.assertEqual(validate_document(document, approval), document)
        self.assertEqual(300 + 6 * (90 + 60) + 300, 1500)

    def test_optional_pace_limit_round_trips(self):
        document, approval = fixture()
        document["workouts"][0]["intervals"][0]["work_pace_limit"] = {
            "fastest_seconds_per_mile": 600,
            "slowest_seconds_per_mile": 1200,
        }
        self.assertEqual(validate_document(document, approval), document)
        for bad in (
            {"fastest_seconds_per_mile": 600},
            {"fastest_seconds_per_mile": 1200, "slowest_seconds_per_mile": 600},
            {"fastest_seconds_per_mile": 100, "slowest_seconds_per_mile": 1200},
            {"fastest_seconds_per_mile": 600.0, "slowest_seconds_per_mile": 1200},
            {
                "fastest_seconds_per_mile": 600,
                "slowest_seconds_per_mile": 1200,
                "extra": 1,
            },
            "fast",
        ):
            value = deepcopy(document)
            value["workouts"][0]["intervals"][0]["work_pace_limit"] = bad
            with self.assertRaises(RunningPlanError):
                validate_document(value, approval)

    def test_final_jog_may_skip_recovery_into_cooldown(self):
        document, approval = fixture()
        document["workouts"][0]["intervals"] = [
            {"work_seconds": 240, "recovery_seconds": 60, "repetitions": 4},
            {"work_seconds": 240, "recovery_seconds": 0, "repetitions": 1},
        ]
        document["workouts"][0]["cooldown_seconds"] = 360
        self.assertEqual(validate_document(document, approval), document)
        for intervals in (
            [
                {"work_seconds": 240, "recovery_seconds": 0, "repetitions": 1},
                {"work_seconds": 240, "recovery_seconds": 60, "repetitions": 4},
            ],
            [{"work_seconds": 240, "recovery_seconds": 0, "repetitions": 2}],
            [{"work_seconds": 240, "recovery_seconds": -60, "repetitions": 1}],
            [{"work_seconds": 240, "recovery_seconds": False, "repetitions": 1}],
        ):
            value = deepcopy(document)
            value["workouts"][0]["intervals"] = intervals
            with self.assertRaises(RunningPlanError):
                validate_document(value, approval)

    def test_window_spans_the_approved_program_up_to_two_weeks(self):
        document, approval = fixture()
        # Planned on a Friday through the Sunday of the following week (10 days): a run on day 9 is delivered.
        approval["plan"] = {"target_start": "2026-11-27", "target_end": "2026-12-06"}
        document.update(week_start="2026-11-27", week_end="2026-12-06")
        document["workouts"][0].update(
            scheduled_at="2026-12-05T10:00:00-08:00", timezone="America/Los_Angeles"
        )
        self.assertEqual(
            validate_document(document, approval)["week_end"], "2026-12-06"
        )
        # Window must match the program's own end date, and may not exceed 14 days.
        for start, end in (("2026-11-27", "2026-12-05"), ("2026-11-27", "2026-12-11")):
            value = deepcopy(document)
            plan_approval = deepcopy(approval)
            value.update(week_start=start, week_end=end)
            plan_approval["plan"] = {"target_start": start, "target_end": "2026-12-06"}
            with self.assertRaises(RunningPlanError):
                validate_document(value, plan_approval)
        value = deepcopy(document)
        long_approval = deepcopy(approval)
        long_approval["plan"] = {
            "target_start": "2026-11-27",
            "target_end": "2026-12-11",
        }
        value.update(week_end="2026-12-11")
        with self.assertRaises(RunningPlanError):
            validate_document(value, long_approval)

    def test_invalid_contract_is_rejected(self):
        document, approval = fixture()
        mutations = [
            lambda d: d.update(approval_id="different"),
            lambda d: d["workouts"][0].update(timezone="bad"),
            lambda d: d["workouts"][0].update(scheduled_at="2026-11-03T10:00:00-05:00"),
            lambda d: d["workouts"][0].update(scheduled_at="2026-10-31T10:00:00"),
            lambda d: d["workouts"][0]["intervals"][0].update(repetitions=0),
            lambda d: d["workouts"][0]["intervals"][0].update(work_seconds=True),
            lambda d: d["workouts"].append(deepcopy(d["workouts"][0])),
        ]
        for mutate in mutations:
            value = deepcopy(document)
            mutate(value)
            with self.assertRaises(RunningPlanError):
                validate_document(value, approval)

    @patch("trainer.migrate.check")
    def test_endpoint_authentication_and_scoping(self, check):
        document, approval = fixture()
        db = MagicMock()
        cursor = db.get_cursor.return_value.__enter__.return_value
        cursor.fetchone.return_value = {"approval": approval}
        app = create_app(db, TOKEN_HASH, "device-athlete")
        status, payload, headers = request(
            app,
            b"",
            PATH_INFO="/v1/training/running-workouts",
            REQUEST_METHOD="GET",
            QUERY_STRING="athlete=someone-else",
        )
        self.assertEqual(status, 200)
        self.assertEqual(payload, document)
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertEqual(cursor.execute.call_args.args[1], ("device-athlete",))
        db.reset_mock()
        self.assertEqual(
            request(
                app,
                b"",
                PATH_INFO="/v1/training/running-workouts",
                REQUEST_METHOD="GET",
                HTTP_AUTHORIZATION="Bearer wrong",
            )[0],
            401,
        )
        db.get_cursor.assert_not_called()

    def test_no_approved_plan_is_empty_not_guessed(self):
        db = MagicMock()
        db.get_cursor.return_value.__enter__.return_value.fetchone.return_value = None
        self.assertEqual(read_running_workouts(db, "test")["workouts"], [])

    def test_invalid_plan_fails_private_without_recording_import_failure(self):
        _, approval = fixture()
        approval["implementation_state"]["watch_running_workouts"]["approval_id"] = (
            "wrong"
        )
        db = MagicMock()
        db.get_cursor.return_value.__enter__.return_value.fetchone.return_value = {
            "approval": approval
        }
        status, payload, _ = request(
            create_app(db, TOKEN_HASH, "test"),
            b"",
            PATH_INFO="/v1/training/running-workouts",
            REQUEST_METHOD="GET",
        )
        self.assertEqual(status, 503)
        self.assertEqual(payload["error"], "service_unavailable")
        self.assertEqual(db.get_cursor.call_count, 1)
