"""Tests for companion iOS app endpoints (/v1/status, /v1/training/week, check-ins, bodyweight)."""

from contextlib import contextmanager
import copy
from datetime import date, datetime, timedelta, timezone
import json
import re
import unittest
from unittest.mock import MagicMock, Mock, patch
from uuid import uuid4

from tests.test_health_upload import TOKEN_HASH, request
from trainer import (
    benchmarks,
    bodyweight,
    food_log_reminder,
    mobile_api,
    nutrition,
    post_workout_review,
)
from trainer.server import create_app

UTC = timezone.utc
NOW = datetime(2026, 12, 20, 18, 0, tzinfo=UTC)


class FakeCursor:
    def __init__(self, state):
        self.state = state
        self._rows = []
        self._one = None
        self.rowcount = 0

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def execute(self, sql, params=()):
        q = " ".join(sql.split()).lower()
        self._rows = []
        self._one = None
        self.rowcount = 0
        if q.startswith("update athlete set"):
            row = self.state.get("athlete")
            if row is not None:
                columns = re.findall(r"(\w+)=%s", q.split(" where ")[0])
                row.update(zip(columns, params[:-1], strict=True))
                self._one = {"dob": row.get("dob"), "sex": row.get("sex")}
        elif "from athlete where athlete_id" in q:
            self._one = self.state.get("athlete")
        elif "from health_upload_receipt" in q:
            self._one = {"latest_generated_at": self.state.get("latest_upload")}
        elif q.startswith("select count(*) as n from food_log"):
            self._one = {
                "n": sum(
                    r["discord_message_id"] == params[1]
                    for r in self.state.get("food_log", [])
                )
            }
        elif q.startswith("insert into food_log"):
            keys = ("athlete_id", "local_date", "discord_message_id", "item_index")
            self.state.setdefault("food_log", []).append(
                dict(zip(keys, params[:4], strict=True))
            )
        elif "from workout" in q:
            self._rows = list(self.state.get("workouts", []))
        elif "from lift_set" in q:
            self._rows = list(self.state.get("lift_sets", []))
        elif "from daily_metrics" in q:
            self._rows = list(self.state.get("daily_metrics", []))
        elif q.startswith("update bot_state set state=%s::jsonb"):
            self.state["bot_state"] = json.loads(params[0])
            self.state["bot_state_writes"] = self.state.get("bot_state_writes", 0) + 1
            self._one = {"tables_ready": False}
        elif q.startswith("update bot_state set state=jsonb_set"):
            key, value, _ = params
            self.state["bot_state"][key] = json.loads(value)
            self.rowcount = 1
        elif "from bot_state" in q and "as value" in q:
            value = self.state.get("bot_state", {}).get(params[0])
            self._one = {"value": copy.deepcopy(value), "tables_ready": False}
        elif "from bot_state" in q:
            self._one = {
                "state": json.loads(json.dumps(self.state.get("bot_state", {}))),
                "tables_ready": False,
            }
        elif "to_regclass" in q:
            self._one = {"ready": False}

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


class FakeLocked:
    def __init__(self, state_dict):
        self.state_dict = state_dict
        self.state = json.loads(json.dumps(state_dict["bot_state"]))

    def replace(self, new_root):
        self.state_dict["bot_state"] = json.loads(json.dumps(new_root))


class FakeStateStore:
    def __init__(self, state_dict):
        self.state_dict = state_dict

    @contextmanager
    def locked(self):
        yield FakeLocked(self.state_dict)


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
            patch(
                "trainer.mobile_api.StateStore",
                lambda d, a, **kw: FakeStateStore(state),
            ),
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

    def reply_with(self, notes, pain_scores, channel="channel"):
        review = {
            "channel_id": channel,
            "sessions": {"s1": {"kind": "lift", "feedback": []}},
            "outbox": {},
            "processed_replies": {},
        }
        state = sample_state()
        state["bot_state"][post_workout_review.STATE_KEY] = review
        body = json.dumps(
            {
                "client_id": "ios-reply-uuid-9",
                "session_id": "s1",
                "phase": "post",
                "notes": notes,
                "pain_scores": pain_scores,
            }
        ).encode()
        with (
            patch(
                "trainer.mobile_api.StateStore",
                lambda d, a, **kw: FakeStateStore(state),
            ),
            patch.object(post_workout_review, "needs_morning", return_value=False),
        ):
            replies = [
                mobile_api.record_checkin_reply(FakeDB(state), "alex", body, now=NOW)
                for _ in range(2)
            ]
        return replies, state["bot_state"][post_workout_review.STATE_KEY]

    def test_urgent_reply_is_answered_in_the_response_and_on_retry(self):
        (first, retry), review = self.reply_with("I passed out after squats", {})
        self.assertEqual(first["urgent"]["level"], "emergency")
        self.assertTrue(first["urgent"]["message"])
        self.assertTrue(retry["duplicate"])
        self.assertEqual(retry["urgent"], first["urgent"])
        queued = review["outbox"]["urgent:app:ios-reply-uuid-9"]
        self.assertEqual(queued["status"], "pending")
        self.assertEqual(
            review["sessions"]["s1"]["feedback"][0]["urgent"]["level"], "emergency"
        )

    def test_severe_pain_score_is_urgent_but_a_concern_name_is_not(self):
        (first, _), _ = self.reply_with("", {"left_knee": 9})
        self.assertEqual(first["urgent"]["level"], "today")
        (first, _), review = self.reply_with("Felt fine", {"chest_tightness": 0})
        self.assertIsNone(first["urgent"])
        self.assertEqual(review["outbox"], {})

    def test_urgent_reply_queues_nothing_without_discord(self):
        (first, _), review = self.reply_with("I passed out", {}, channel="app")
        self.assertEqual(first["urgent"]["level"], "emergency")
        self.assertEqual(review["outbox"], {})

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
            patch(
                "trainer.mobile_api.StateStore",
                lambda d, a, **kw: FakeStateStore(state),
            ),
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


RUN_ROW = {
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
NOTE_TEXT = "Chicken bowl and a protein shake"


class MemoryKeyStore:
    """One job's load/save over a shared root, like ReviewStore or BodyweightStore."""

    def __init__(self, root, key):
        self.root, self.key = root, key

    def load(self):
        return copy.deepcopy(self.root)

    def save(self, state):
        self.root[self.key] = copy.deepcopy(state)


class RealStateStoreTests(unittest.TestCase):
    """App writes through the real StateStore, over a fake cursor."""

    def setUp(self):
        self.state = sample_state()
        self.state["workouts"] = [dict(RUN_ROW)]
        self.db = FakeDB(self.state)
        for p in (
            patch("trainer.state_store.active_concerns", return_value=[]),
            patch("trainer.settings.get", return_value=None),
        ):
            p.start()
            self.addCleanup(p.stop)

    def record_everything(self):
        item = mobile_api.read_pending_checkins(self.db, "alex", now=NOW)["items"][0]
        reply = json.dumps(
            {
                "client_id": "ios-reply-uuid-1234",
                "session_id": item["id"],
                "phase": "post",
                "effort_0_10": 5,
            }
        ).encode()
        first = mobile_api.record_checkin_reply(self.db, "alex", reply, now=NOW)
        again = mobile_api.record_checkin_reply(self.db, "alex", reply, now=NOW)
        weight = json.dumps(
            {"client_id": "ios-weight-uuid-5678", "weight": 182.4, "unit": "lb"}
        ).encode()
        mobile_api.record_bodyweight(self.db, "alex", weight, now=NOW)
        note = json.dumps({"client_id": "ios-food-note-0001", "text": NOTE_TEXT})
        mobile_api.record_food_log(self.db, "alex", note.encode(), now=NOW)
        return item, first, again

    def test_checkin_weigh_in_and_food_note_are_saved(self):
        item, first, again = self.record_everything()
        self.assertFalse(first["duplicate"])
        self.assertTrue(again["duplicate"])
        root = self.state["bot_state"]
        self.assertIn("approved_coaching_weeks", root)
        session = root[post_workout_review.STATE_KEY]["sessions"][item["id"]]
        self.assertEqual([f["effort_0_10"] for f in session["feedback"]], [5])
        entry = root[bodyweight.KEY]["entries"]["2026-12-20"]
        self.assertEqual(entry["source"], "ios_app")
        notes = root[food_log_reminder.KEY]["app_entries"]["2026-12-20"]
        self.assertEqual([n["status"] for n in notes], ["pending_parse"])

    def test_app_food_note_reaches_the_coach_and_is_logged_once(self):
        self.record_everything()
        reminder = self.state["bot_state"][food_log_reminder.KEY]
        self.assertEqual(
            nutrition.unlogged_app_notes(reminder),
            [
                {
                    "message_id": "app:ios-food-note-0001",
                    "local_date": "2026-12-20",
                    "text": NOTE_TEXT,
                    "received_at": NOW.isoformat(),
                }
            ],
        )
        spec = {
            "local_date": "2026-12-20",
            "discord_message_id": "app:ios-food-note-0001",
            "words": NOTE_TEXT,
            "items": [{"item": "chicken bowl", "nutrients": {"protein_g": 45}}],
        }
        with self.db.get_cursor() as c:
            self.assertEqual(nutrition.log_items(c, "alex", spec)["status"], "logged")
        with self.db.get_cursor() as c:
            again = nutrition.log_items(c, "alex", spec)
        self.assertEqual(again["status"], "already_logged")
        self.assertEqual(len(self.state["food_log"]), 1)
        reminder = self.state["bot_state"][food_log_reminder.KEY]
        self.assertEqual(reminder["app_entries"]["2026-12-20"][0]["status"], "parsed")
        self.assertEqual(nutrition.unlogged_app_notes(reminder), [])

        unknown = dict(spec, discord_message_id="app:not-a-real-note")
        with self.db.get_cursor() as c, self.assertRaises(nutrition.NutritionError):
            nutrition.log_items(c, "alex", unknown)
        self.assertEqual(len(self.state["food_log"]), 1)

    def test_app_note_typed_in_the_morning_can_be_logged_for_yesterday(self):
        self.record_everything()
        spec = {
            "local_date": "2026-12-19",
            "discord_message_id": "app:ios-food-note-0001",
            "words": NOTE_TEXT,
            "items": [{"item": "chicken bowl", "nutrients": {"protein_g": 45}}],
        }
        with self.db.get_cursor() as c:
            self.assertEqual(nutrition.log_items(c, "alex", spec)["status"], "logged")
        self.assertEqual(str(self.state["food_log"][0]["local_date"]), "2026-12-19")
        reminder = self.state["bot_state"][food_log_reminder.KEY]
        self.assertEqual(nutrition.unlogged_app_notes(reminder), [])

    def test_discord_setup_adopts_state_the_app_created(self):
        item, _, _ = self.record_everything()
        root = copy.deepcopy(self.state["bot_state"])
        api = Mock(channel="coach", user="athlete-1", bot_id="bot")
        api.messages.return_value = []
        api.request.return_value = [{"id": "900"}]
        review_store = MemoryKeyStore(root, post_workout_review.STATE_KEY)
        self.assertEqual(
            post_workout_review.tick(review_store, api, now=NOW),
            {"status": "not_initialized"},
        )

        from trainer.commands import run_workout_reviews as worker

        lock_db = Mock()
        lock_db.get_cursor.return_value = MagicMock()
        cursor = lock_db.get_cursor.return_value.__enter__.return_value
        cursor.fetchone.return_value = {"acquired": True}
        lock_db.get_cursor.return_value.__exit__.return_value = False
        env = dict(
            DATABASE_URL="postgresql://example.invalid/test",
            DISCORD_BOT_TOKEN="test",
            DISCORD_CHANNEL_ID="coach",
            DISCORD_ATHLETE_USER_ID="athlete-1",
            TRAINER_ATHLETE_ID="alex",
        )
        with (
            patch.dict("os.environ", env, clear=True),
            patch("sys.argv", ["worker", "--initialize"]),
            patch.object(worker, "Database", return_value=lock_db),
            patch("trainer.migrate.check"),
            patch.object(worker, "DiscordAPI", return_value=api),
            patch.object(worker, "ReviewStore", return_value=review_store),
            patch("builtins.print"),
        ):
            self.assertEqual(worker.main(), 0)
        review = root[post_workout_review.STATE_KEY]
        self.assertEqual(
            (review["channel_id"], review["user_id"], review["cursor"]),
            ("coach", "athlete-1", "900"),
        )
        self.assertEqual(len(review["sessions"][item["id"]]["feedback"]), 1)

        bw_store = MemoryKeyStore(root, bodyweight.KEY)
        bw_cfg = bodyweight.config({"BODYWEIGHT_PROMPT_ENABLED": "true"})
        result = bodyweight.tick(bw_store, api, bw_cfg, now=NOW, dry_run=True)
        self.assertEqual(result["status"], "dry_run")

        food_api = Mock(channel="nutrition", user="athlete-1", bot_id="bot")
        food_cfg = food_log_reminder.config(
            {
                "FOOD_LOG_REMINDER_ENABLED": "true",
                "NUTRITION_CHANNEL_ID": "nutrition",
                "DISCORD_CHANNEL_ID": "coach",
            }
        )
        evening = datetime(2026, 12, 21, 4, 50, tzinfo=UTC)  # 20:50 Pacific, Dec 20
        food_store = MemoryKeyStore(root, food_log_reminder.KEY)
        result = food_log_reminder.tick(food_store, food_api, food_cfg, now=evening)
        self.assertEqual(result["sent"], 0)
        food_api.send.assert_not_called()


class ProfileTests(unittest.TestCase):
    def setUp(self):
        self.state = sample_state()
        self.app = create_app(FakeDB(self.state), TOKEN_HASH, "alex")
        p = patch("trainer.migrate.check")
        p.start()
        self.addCleanup(p.stop)

    def post(self, payload):
        return request(
            self.app, payload, PATH_INFO="/v1/profile", REQUEST_METHOD="POST"
        )[:2]

    def test_each_birthday_precision_is_saved_without_echoing_the_day(self):
        for payload, stored in (
            ({"birth_year": 1999}, date(1999, 7, 1)),
            ({"birth_year": 1999, "birth_month": 6}, date(1999, 6, 15)),
            (
                {"birth_year": 1999, "birth_month": 6, "birth_day": 15},
                date(1999, 6, 15),
            ),
        ):
            status, body = self.post(payload)
            self.assertEqual(status, 200, payload)
            self.assertEqual(self.state["athlete"]["dob"], stored)
            age = benchmarks.age_from_dob(stored)
            self.assertIsNotNone(age)
            self.assertEqual(
                body, {"version": 1, "status": "saved", "age": age, "sex": None}
            )

    def test_omitted_fields_are_kept_and_null_clears(self):
        self.post({"birth_year": 1999, "sex": "male"})
        age = benchmarks.age_from_dob(date(1999, 7, 1))
        status, body = self.post({"sex": "female"})
        self.assertEqual((status, body["age"], body["sex"]), (200, age, "female"))
        self.assertEqual(self.state["athlete"]["dob"], date(1999, 7, 1))
        status, body = self.post({})
        self.assertEqual((status, body["age"], body["sex"]), (200, age, "female"))
        status, body = self.post({"birth_year": None})
        self.assertEqual((status, body["age"], body["sex"]), (200, None, "female"))
        status, body = self.post({"sex": None})
        self.assertEqual((status, body["sex"]), (200, None))
        self.assertIsNone(self.state["athlete"]["dob"])

    def test_invalid_values_are_refused_and_nothing_changes(self):
        for payload, error in (
            ({"birth_month": 6}, "invalid_birthday"),
            ({"birth_year": 1999, "birth_day": 3}, "invalid_birthday"),
            ({"birth_year": None, "birth_month": 6}, "invalid_birthday"),
            (
                {"birth_year": 1999, "birth_month": 2, "birth_day": 30},
                "invalid_birthday",
            ),
            ({"birth_year": 1999, "birth_month": 13}, "invalid_birthday"),
            ({"birth_year": datetime.now(UTC).year - 5}, "invalid_birthday"),
            ({"birth_year": 1900}, "invalid_birthday"),
            ({"birth_year": "1999"}, "invalid_birthday"),
            ({"birth_year": True}, "invalid_birthday"),
            ({"sex": "other"}, "invalid_sex"),
        ):
            status, body = self.post(payload)
            self.assertEqual((status, body["error"]), (422, error), payload)
        self.assertNotIn("dob", self.state["athlete"])
        self.assertNotIn("sex", self.state["athlete"])

    def test_missing_athlete_row_is_unavailable(self):
        self.state["athlete"] = None
        status, body = self.post({"sex": "male"})
        self.assertEqual((status, body["error"]), (503, "athlete_unavailable"))

    def test_status_advertises_profile(self):
        with patch("trainer.settings.get", return_value=None):
            _, payload, _ = request(
                self.app, b"", PATH_INFO="/v1/status", REQUEST_METHOD="GET"
            )
        self.assertTrue(payload["capabilities"]["profile"])


if __name__ == "__main__":
    unittest.main()
