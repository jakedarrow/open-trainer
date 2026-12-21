"""Tests for companion iOS app endpoints (/v1/status, /v1/training/week, check-ins, bodyweight)."""

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import json
import unittest
from unittest.mock import MagicMock, patch
from uuid import uuid4

from tests.test_health_upload import TOKEN_HASH, request
from trainer import bodyweight, mobile_api, post_workout_review
from trainer.server import create_app

UTC = timezone.utc
NOW = datetime(2026, 12, 20, 18, 0, tzinfo=UTC)


class FakeCursor:
    def __init__(self, state):
        self.state = state
        self._rows = []
        self._one = None

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def execute(self, sql, params=()):
        q = " ".join(sql.split()).lower()
        self._rows = []
        self._one = None
        if "from athlete where athlete_id" in q:
            self._one = self.state.get("athlete")
        elif "from health_upload_receipt" in q:
            self._one = {"latest_generated_at": self.state.get("latest_upload")}
        elif "from workout" in q:
            self._rows = list(self.state.get("workouts", []))
        elif "from lift_set" in q:
            self._rows = list(self.state.get("lift_sets", []))
        elif "from daily_metrics" in q:
            self._rows = list(self.state.get("daily_metrics", []))
        elif "to_regclass" in q:
            self._one = {"ready": False}
        elif "from bot_state" in q:
            self._one = {
                "state": self.state.get("bot_state", {}),
                "tables_ready": False,
            }

    def fetchone(self):
        return self._one

    def fetchall(self):
        return self._rows


class FakeDB:
    def __init__(self, state):
        self.state = state

    @contextmanager
    def get_cursor(self):
        yield FakeCursor(self.state)


class FakeStateStore:
    def __init__(self, state_dict):
        self.state_dict = state_dict

    @contextmanager
    def locked(self):
        root = json.loads(json.dumps(self.state_dict["bot_state"]))

        def replace(new_root):
            self.state_dict["bot_state"] = json.loads(json.dumps(new_root))

        yield root, replace


def sample_state():
    run_id = str(uuid4())
    watch_doc = {
        "version": 1,
        "approval_id": "week-2026-12-21-abc123",
        "week_start": "2026-12-21",
        "week_end": "2026-12-27",
        "workouts": [
            {
                "id": run_id,
                "title": "Easy Run",
                "scheduled_at": "2026-12-22T07:30:00-08:00",
                "timezone": "America/Los_Angeles",
                "warmup_seconds": 300,
                "cooldown_seconds": 300,
                "intervals": [
                    {"work_seconds": 180, "recovery_seconds": 60, "repetitions": 5}
                ],
                "instructions": "Easy conversational pace",
                "condition": "Keep effort easy.",
            }
        ],
        "sessions": {"tue-run": run_id},
    }
    approval = {
        "status": "approved",
        "approval_id": "week-2026-12-21-abc123",
        "plan": {
            "title": "Week of Dec 21",
            "target_start": "2026-12-21",
            "target_end": "2026-12-27",
            "days": [
                {
                    "session_id": "mon-upper",
                    "date": "2026-12-21",
                    "zone": "America/Los_Angeles",
                    "kind": "lift",
                    "track_completion": True,
                    "event": {
                        "summary": "Upper A",
                        "description": "Bench 3x8\nRow 3x10",
                        "start": {"dateTime": "2026-12-21T07:00:00-08:00"},
                        "end": {"dateTime": "2026-12-21T07:55:00-08:00"},
                    },
                },
                {
                    "session_id": "tue-run",
                    "date": "2026-12-22",
                    "zone": "America/Los_Angeles",
                    "kind": "run",
                    "track_completion": True,
                    "event": {
                        "summary": "Easy Run",
                        "description": "25 min walk/jog",
                        "start": {"dateTime": "2026-12-22T07:30:00-08:00"},
                        "end": {"dateTime": "2026-12-22T07:55:00-08:00"},
                    },
                },
                {
                    "session_id": "wed-recovery",
                    "date": "2026-12-23",
                    "zone": "America/Los_Angeles",
                    "kind": "recovery",
                    "track_completion": False,
                    "event": {
                        "summary": "Recovery Walk",
                        "description": "20 min flat walk",
                        "start": {"date": "2026-12-23"},
                        "end": {"date": "2026-12-24"},
                    },
                },
            ],
        },
        "implementation_state": {
            "watch_running_workouts": watch_doc,
            "hevy_routines": {
                "routine_specs": {
                    "mon-upper": {
                        "exercises": [
                            {
                                "title": "Bench Press (Barbell)",
                                "sets": [
                                    {"type": "warmup", "reps": 10},
                                    {
                                        "type": "normal",
                                        "rep_range_start": 8,
                                        "rep_range_end": 10,
                                    },
                                    {
                                        "type": "normal",
                                        "rep_range_start": 8,
                                        "rep_range_end": 10,
                                    },
                                    {
                                        "type": "normal",
                                        "rep_range_start": 8,
                                        "rep_range_end": 10,
                                    },
                                ],
                                "notes": "Leave 2 reps in reserve",
                            }
                        ]
                    }
                }
            },
        },
    }
    return {
        "athlete": {
            "athlete_id": "alex",
            "name": "Alex",
            "home_tz": "America/Los_Angeles",
            "current_tz": "America/Los_Angeles",
            "unit_pref": "imperial",
        },
        "latest_upload": NOW - timedelta(hours=1),
        "workouts": [
            {
                "source": "hevy",
                "external_id": "h1",
                "workout_type": "Strength Training",
                "start_time": datetime(2026, 12, 21, 15, 0, tzinfo=UTC),
                "end_time": datetime(2026, 12, 21, 15, 50, tzinfo=UTC),
                "duration_min": 50.0,
                "avg_heart_rate_bpm": 118.0,
                "effort_score_estimated": None,
                "effort_score_user": None,
                "notes": "Upper A",
            }
        ],
        "lift_sets": [],
        "daily_metrics": [],
        "bot_state": {
            "current_approved_coaching_week": "2026-12-21",
            "approved_coaching_weeks": {"2026-12-21": approval},
        },
    }


class MobileAPITests(unittest.TestCase):
    def test_status_endpoint_returns_preferences_without_secrets(self):
        state = sample_state()
        db = FakeDB(state)
        app = create_app(db, TOKEN_HASH, "alex")
        with (
            patch("trainer.migrate.check"),
            patch("trainer.settings.get", return_value=None),
        ):
            status, payload, headers = request(
                app, b"", PATH_INFO="/v1/status", REQUEST_METHOD="GET"
            )
        self.assertEqual(status, 200)
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertEqual(payload["status"], "ok")
        self.assertEqual(payload["athlete_name"], "Alex")
        self.assertEqual(payload["units"], "lb")
        self.assertTrue(payload["capabilities"]["week_view"])
        self.assertNotIn("athlete_id", payload)

    def test_status_rejects_bad_token(self):
        app = create_app(MagicMock(), TOKEN_HASH, "alex")
        status, _, _ = request(
            app,
            b"",
            PATH_INFO="/v1/status",
            REQUEST_METHOD="GET",
            HTTP_AUTHORIZATION="Bearer nope",
        )
        self.assertEqual(status, 401)

    def test_approved_week_returns_all_sessions_completion_exercises_and_watch_run(
        self,
    ):
        state = sample_state()
        db = FakeDB(state)
        app = create_app(db, TOKEN_HASH, "alex")
        approval = state["bot_state"]["approved_coaching_weeks"]["2026-12-21"]
        with (
            patch("trainer.migrate.check"),
            patch("trainer.state_store.approved_week", return_value=approval),
            patch("trainer.settings.get", return_value=None),
        ):
            status, payload, _ = request(
                app, b"", PATH_INFO="/v1/training/week", REQUEST_METHOD="GET"
            )
        self.assertEqual(status, 200)
        self.assertEqual(payload["title"], "Week of Dec 21")
        self.assertEqual(len(payload["sessions"]), 3)
        mon, tue, wed = payload["sessions"]
        self.assertEqual(mon["id"], "mon-upper")
        self.assertTrue(mon["completed"])
        self.assertEqual(mon["exercises"][0]["title"], "Bench Press (Barbell)")
        self.assertEqual(mon["exercises"][0]["sets"], 3)
        self.assertEqual(mon["exercises"][0]["reps"], "8-10")
        self.assertEqual(tue["kind"], "run")
        self.assertFalse(tue["completed"])
        self.assertIsNotNone(tue["watch_run"])
        self.assertTrue(wed["all_day"])
        self.assertFalse(wed["track_completion"])

    def test_pending_checkins_discovers_workout_and_accepts_idempotent_reply(self):
        state = sample_state()
        state["workouts"] = [
            {
                "source": "apple_health",
                "external_id": "run-123",
                "workout_type": "Running",
                "start_time": NOW - timedelta(minutes=60),
                "end_time": NOW - timedelta(minutes=30),
                "duration_min": 30.0,
                "avg_heart_rate_bpm": 142.0,
                "effort_score_estimated": None,
                "effort_score_user": None,
                "notes": None,
            }
        ]
        db = FakeDB(state)

        with (
            patch("trainer.mobile_api.StateStore", lambda d, a: FakeStateStore(state)),
            patch("trainer.state_store.active_concerns", return_value=[]),
            patch("trainer.settings.get", return_value=None),
        ):
            pending = mobile_api.read_pending_checkins(db, "alex", now=NOW)
            self.assertEqual(len(pending["items"]), 1)
            item = pending["items"][0]
            self.assertEqual(item["phase"], "post")
            self.assertTrue(item["ask_effort"])
            self.assertFalse(pending["bodyweight"]["logged_today"])

            review_state = state["bot_state"][post_workout_review.STATE_KEY]
            review_state["outbox"]["post:" + item["id"]] = {
                "status": "pending",
                "session_id": item["id"],
                "phase": "post",
            }

            reply_body = json.dumps(
                {
                    "client_id": "ios-reply-uuid-1234",
                    "session_id": item["id"],
                    "phase": "post",
                    "effort_0_10": 5,
                    "notes": "Felt easy and steady",
                }
            ).encode()
            first = mobile_api.record_checkin_reply(db, "alex", reply_body, now=NOW)
            self.assertEqual(first["status"], "recorded")
            self.assertFalse(first["duplicate"])
            self.assertEqual(first["review_status"], "ready_for_coach_review")

            second = mobile_api.record_checkin_reply(db, "alex", reply_body, now=NOW)
            self.assertTrue(second["duplicate"])

            saved_state = state["bot_state"][post_workout_review.STATE_KEY]
            self.assertEqual(
                saved_state["outbox"]["post:" + item["id"]]["status"], "expired"
            )
            self.assertEqual(len(saved_state["sessions"][item["id"]]["feedback"]), 1)
            after = mobile_api.read_pending_checkins(db, "alex", now=NOW)
            self.assertEqual(after["items"], [])

    def test_record_bodyweight_saves_idempotently_and_shows_in_weight_records(self):
        state = sample_state()
        db = FakeDB(state)
        body = json.dumps(
            {
                "client_id": "ios-weight-uuid-5678",
                "weight": 182.4,
                "unit": "lb",
                "local_date": "2026-12-20",
            }
        ).encode()
        with (
            patch("trainer.mobile_api.StateStore", lambda d, a: FakeStateStore(state)),
            patch("trainer.settings.get", return_value=None),
        ):
            res1 = mobile_api.record_bodyweight(db, "alex", body, now=NOW)
            res2 = mobile_api.record_bodyweight(db, "alex", body, now=NOW)
        self.assertEqual(res1["status"], "recorded")
        self.assertFalse(res1["duplicate"])
        self.assertAlmostEqual(res1["weight_lb"], 182.4, places=1)
        self.assertTrue(res2["duplicate"])

        bw_state = state["bot_state"][bodyweight.KEY]
        self.assertEqual(bw_state["entries"]["2026-12-20"]["source"], "ios_app")
        with db.get_cursor() as cur:
            recs = bodyweight.weight_records(
                cur,
                "alex",
                NOW.date(),
                NOW.date() - timedelta(days=7),
                bw_state,
            )
        self.assertEqual(recs[NOW.date()]["source"], "ios_app")
        self.assertTrue(recs[NOW.date()]["evidence_ref"].startswith("weight:ios_app:"))

    def test_validation_rejects_bad_checkin_and_bodyweight_payloads(self):
        state = sample_state()
        db = FakeDB(state)
        app = create_app(db, TOKEN_HASH, "alex")
        with patch("trainer.migrate.check"):
            for payload in (
                {
                    "client_id": "short",
                    "session_id": "s1",
                    "phase": "post",
                    "effort_0_10": 5,
                },
                {
                    "client_id": "valid-client-id-1",
                    "session_id": "s1",
                    "phase": "bad",
                    "effort_0_10": 5,
                },
                {
                    "client_id": "valid-client-id-1",
                    "session_id": "s1",
                    "phase": "post",
                    "effort_0_10": 15,
                },
                {"client_id": "valid-client-id-1", "session_id": "s1", "phase": "post"},
            ):
                status, _, _ = request(
                    app, payload, PATH_INFO="/v1/checkins/reply", REQUEST_METHOD="POST"
                )
                self.assertEqual(status, 422)

            for payload in (
                {"client_id": "valid-client-id-1", "weight": 20, "unit": "lb"},
                {"client_id": "valid-client-id-1", "weight": 180, "unit": "stones"},
            ):
                status, _, _ = request(
                    app, payload, PATH_INFO="/v1/bodyweight", REQUEST_METHOD="POST"
                )
                self.assertEqual(status, 422)


if __name__ == "__main__":
    unittest.main()
