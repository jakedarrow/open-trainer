"""Tests for native OpenTrainer lift tracker APIs and opentrainer strength reader generalization."""

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import json
import unittest
from unittest.mock import patch

from tests.test_health_upload import TOKEN_HASH, request
from tests.test_mobile_api import FakeStateStore, sample_state
from trainer import (
    injury_phases,
    mobile_api,
    post_workout_review,
    trainer_metrics,
)
from trainer.server import create_app

UTC = timezone.utc
NOW = datetime(2026, 12, 21, 18, 0, tzinfo=UTC)


class LiftFakeCursor:
    """In-memory cursor supporting workout, lift_set, source_connection, athlete, and bot_state."""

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
        elif q.startswith("select external_id from workout"):
            _, wid = params
            found = next(
                (
                    w
                    for w in self.state["workouts"]
                    if w["source"] == "opentrainer" and w["external_id"] == wid
                ),
                None,
            )
            self._one = {"external_id": found["external_id"]} if found else None
        elif q.startswith("select count(*) as n from lift_set"):
            _, wid = params
            n = sum(
                1
                for s in self.state["lift_sets"]
                if s["source"] == "opentrainer" and s["workout_external_id"] == wid
            )
            self._one = {"n": n}
        elif q.startswith("insert into workout"):
            row = dict(params)
            existing_idx = next(
                (
                    i
                    for i, w in enumerate(self.state["workouts"])
                    if w["source"] == row["source"]
                    and w["external_id"] == row["external_id"]
                ),
                None,
            )
            if existing_idx is not None:
                self.state["workouts"][existing_idx].update(row)
                self._one = {"is_new": False}
            else:
                self.state["workouts"].append(row)
                self._one = {"is_new": True}
        elif q.startswith("select external_id from lift_set"):
            _, src, wid = params
            self._rows = [
                {"external_id": s["external_id"]}
                for s in self.state["lift_sets"]
                if s["source"] == src and s["workout_external_id"] == wid
            ]
        elif q.startswith("delete from lift_set"):
            _, src, wid = params
            self.state["lift_sets"] = [
                s
                for s in self.state["lift_sets"]
                if not (s["source"] == src and s["workout_external_id"] == wid)
            ]
        elif q.startswith("insert into lift_set"):
            row = dict(params)
            self.state["lift_sets"].append(row)
            self._one = {"is_new": True}
        elif q.startswith("insert into source_connection"):
            src = params["source_type"] if isinstance(params, dict) else params[1]
            self.state.setdefault("source_connections", {})[src] = {
                "status": params["status"] if isinstance(params, dict) else params[3],
                "metadata": params["metadata"]
                if isinstance(params, dict)
                else params[4],
            }
            self._one = {"id": 1}
        elif q.startswith("update source_connection"):
            src = params["source_type"] if isinstance(params, dict) else params[1]
            if src in self.state.get("source_connections", {}):
                self.state["source_connections"][src]["last_success"] = True
        elif "from lift_set s join workout w" in q:
            sources = set(params[1])
            workouts_by_key = {
                (w["source"], w["external_id"]): w for w in self.state["workouts"]
            }
            joined = []
            for s in self.state["lift_sets"]:
                if s["source"] not in sources:
                    continue
                if len(params) == 4 and not (
                    s["exercise_id"] == params[2] or s["exercise_title"] in params[3]
                ):
                    continue
                w = workouts_by_key.get((s["source"], s["workout_external_id"]))
                if not w:
                    continue
                joined.append(
                    {
                        **s,
                        "start_time": w["start_time"],
                        "end_time": w["end_time"],
                        "notes": w.get("notes"),
                    }
                )
            joined.sort(
                key=lambda r: (r["start_time"], -(r.get("set_order") or 0)),
                reverse=True,
            )
            self._rows = joined[:4000] if "limit 4000" in q else joined
        elif "from lift_set" in q:
            rows = list(self.state["lift_sets"])
            if "workout_external_id=any" in q:
                sources = set(params[1])
                wids = set(params[2])
                rows = [
                    r
                    for r in rows
                    if r["source"] in sources and r["workout_external_id"] in wids
                ]
            elif "source=any" in q:
                sources = set(params[1])
                rows = [r for r in rows if r["source"] in sources]
            rows.sort(key=lambda r: r["performed_at"], reverse=True)
            self._rows = rows[:4000] if "limit 4000" in q else rows
        elif "from food_log" in q:
            if "discord_message_id=" in q:
                _, msg_id = params
                self._one = next(
                    (
                        r
                        for r in self.state.get("food_logs", [])
                        if r.get("discord_message_id") == msg_id
                    ),
                    None,
                )
            else:
                _, day = params
                self._rows = [
                    r
                    for r in self.state.get("food_logs", [])
                    if str(r.get("local_date")) == str(day)
                ]
        elif q.startswith("insert into food_log"):
            (
                athlete_id,
                day,
                msg_id,
                words,
                item_name,
                portion_id,
                amount,
                nut_json,
                tolerance,
                status,
                logged_at,
            ) = params
            logs = self.state.setdefault("food_logs", [])
            new_id = len(logs) + 1
            logs.append(
                {
                    "id": new_id,
                    "athlete_id": athlete_id,
                    "local_date": day,
                    "discord_message_id": msg_id,
                    "words": words,
                    "item": item_name,
                    "portion_id": portion_id,
                    "amount": amount,
                    "nutrients": json.loads(nut_json),
                    "tolerance": tolerance,
                    "status": status,
                    "logged_at": logged_at,
                }
            )
            self._one = {"id": new_id}
        elif "from food_portion" in q:
            if "and id=" in q:
                _, pid = params
                self._one = next(
                    (p for p in self.state.get("food_portions", []) if p["id"] == pid),
                    None,
                )
            else:
                self._rows = list(self.state.get("food_portions", []))
        elif "from workout" in q:
            rows = list(self.state["workouts"])
            if "source=any" in q:
                sources = set(params[1])
                limit = int(params[2])
                rows = [r for r in rows if r["source"] in sources]
                rows.sort(key=lambda r: r["start_time"], reverse=True)
                rows = rows[:limit]
            elif "limit" in q:
                limit = int(params[-1])
                if "lower(workout_type) in ('running', 'run')" in q:
                    rows = [
                        r
                        for r in rows
                        if r["workout_type"].lower() in ("running", "run")
                    ]
                rows.sort(key=lambda r: r["start_time"], reverse=True)
                rows = rows[:limit]
            self._rows = rows
        elif "from bot_state" in q:
            bs = self.state.get("bot_state", {})
            if "as value" in q and params:
                self._one = {"value": bs.get(params[0]), "tables_ready": False}
            else:
                self._one = {
                    "state": bs,
                    "tables_ready": False,
                }
        elif "to_regclass" in q:
            self._one = {"ready": False}

    def fetchone(self):
        return self._one

    def fetchall(self):
        return self._rows


class LiftFakeDB:
    def __init__(self, state):
        self.state = state

    @contextmanager
    def get_cursor(self):
        yield LiftFakeCursor(self.state)


class LiftTrackerAPITests(unittest.TestCase):
    def _base_state(self):
        state = sample_state()
        state["workouts"] = [
            {
                "source": "hevy",
                "external_id": "hevy-w1",
                "workout_type": "Strength Training",
                "start_time": datetime(2026, 12, 18, 15, 0, tzinfo=UTC),
                "end_time": datetime(2026, 12, 18, 15, 50, tzinfo=UTC),
                "duration_min": 50.0,
                "notes": "Upper A (Hevy)",
            }
        ]
        state["lift_sets"] = [
            {
                "source": "hevy",
                "external_id": "hevy-w1-0-0",
                "workout_external_id": "hevy-w1",
                "exercise_id": "ex_bench_press",
                "exercise_title": "Bench Press (Barbell)",
                "weight_kg": 80.0,
                "reps": 8,
                "rpe": 8.0,
                "set_type": "normal",
                "set_order": 1,
                "performed_at": datetime(2026, 12, 18, 15, 10, tzinfo=UTC),
            },
            {
                "source": "hevy",
                "external_id": "hevy-w1-1-0",
                "workout_external_id": "hevy-w1",
                "exercise_id": "custom:landmine-press",
                "exercise_title": "Single Arm Landmine Press",
                "weight_kg": 25.0,
                "reps": 10,
                "rpe": 7.5,
                "set_type": "normal",
                "set_order": 2,
                "performed_at": datetime(2026, 12, 18, 15, 25, tzinfo=UTC),
            },
        ]
        return state

    def test_status_advertises_lifts_capability(self):
        state = self._base_state()
        app = create_app(LiftFakeDB(state), TOKEN_HASH, "alex")
        with (
            patch("trainer.migrate.check"),
            patch("trainer.settings.get", return_value=None),
        ):
            status, payload, _ = request(
                app, b"", PATH_INFO="/v1/status", REQUEST_METHOD="GET"
            )
        self.assertEqual(status, 200)
        self.assertTrue(payload["capabilities"]["lifts"])

    def test_approved_week_exposes_prescribed_weights_rest_and_exercise_id(self):
        state = self._base_state()
        approval = state["bot_state"]["approved_coaching_weeks"]["2026-12-21"]
        approval["implementation_state"]["hevy_routines"]["routine_specs"]["mon-upper"][
            "exercises"
        ][0]["rest_seconds"] = 150
        approval["implementation_state"]["hevy_routines"]["routine_specs"]["mon-upper"][
            "exercises"
        ][0]["sets"][1]["weight_lb"] = 185

        app = create_app(LiftFakeDB(state), TOKEN_HASH, "alex")
        with (
            patch("trainer.migrate.check"),
            patch("trainer.state_store.approved_week", return_value=approval),
            patch("trainer.settings.get", return_value=None),
        ):
            status, payload, _ = request(
                app, b"", PATH_INFO="/v1/training/week", REQUEST_METHOD="GET"
            )
        self.assertEqual(status, 200)
        bench = payload["sessions"][0]["exercises"][0]
        self.assertEqual(bench["title"], "Bench Press (Barbell)")
        self.assertIsNotNone(bench["exercise_id"])
        self.assertEqual(bench["rest_seconds"], 150)
        self.assertEqual(len(bench["prescribed_sets"]), 4)
        self.assertEqual(bench["prescribed_sets"][0]["set_type"], "warmup")
        self.assertEqual(bench["prescribed_sets"][0]["target_reps"], 10)
        self.assertAlmostEqual(
            bench["prescribed_sets"][1]["target_weight_kg"], 83.91, places=1
        )
        self.assertEqual(bench["prescribed_sets"][1]["rep_range_start"], 8)
        self.assertEqual(bench["prescribed_sets"][1]["rep_range_end"], 10)

    def test_get_exercises_returns_library_custom_last_performed_and_concerns(self):
        state = self._base_state()
        concerns = [
            {
                "id": "left-shoulder",
                "concern_id": "left-shoulder",
                "canonical_region": "shoulder_anterior",
                "region": "shoulder_anterior",
                "side": "left",
                "phase": "rebuild",
                "status": "active",
                "pain_limit": 2,
                "loads": {"joint_stress_points": ["shoulder_anterior"]},
            }
        ]
        app = create_app(LiftFakeDB(state), TOKEN_HASH, "alex")
        with (
            patch("trainer.migrate.check"),
            patch("trainer.state_store.active_concerns", return_value=concerns),
            patch("trainer.settings.get", return_value=None),
        ):
            status, payload, headers = request(
                app, b"", PATH_INFO="/v1/exercises", REQUEST_METHOD="GET"
            )
        self.assertEqual(status, 200)
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertEqual(payload["units"], "lb")
        self.assertGreater(len(payload["exercises"]), 50)

        bench = next(
            e for e in payload["exercises"] if e["title"] == "Bench Press (Barbell)"
        )
        self.assertFalse(bench["is_custom"])
        self.assertIsNotNone(bench["last_performed"])
        self.assertEqual(bench["last_performed"]["date"], "2026-12-18")
        self.assertEqual(bench["last_performed"]["sets"][0]["weight_kg"], 80.0)
        self.assertEqual(bench["last_performed"]["sets"][0]["reps"], 8)

        custom = next(
            e for e in payload["exercises"] if e["id"] == "custom:landmine-press"
        )
        self.assertTrue(custom["is_custom"])
        self.assertEqual(custom["title"], "Single Arm Landmine Press")
        self.assertEqual(custom["last_performed"]["sets"][0]["weight_kg"], 25.0)

        self.assertEqual(len(payload["active_concerns"]), 1)
        self.assertEqual(payload["active_concerns"][0]["concern_id"], "left-shoulder")
        self.assertIn(bench["id"], payload["active_concerns"][0]["loaded_exercise_ids"])

    def test_post_lift_workout_saves_atomically_with_inline_checkin_and_idempotency(
        self,
    ):
        state = self._base_state()
        db = LiftFakeDB(state)
        workout_payload = {
            "client_id": "client-lift-uuid-1001",
            "workout_id": "workout-lift-uuid-2001",
            "title": "Upper A",
            "planned_session_id": "mon-upper",
            "start_time": (NOW - timedelta(minutes=52)).isoformat(),
            "end_time": NOW.isoformat(),
            "notes": "Strong top set",
            "sets": [
                {
                    "id": "set-uuid-1",
                    "exercise_id": "ex_bench_press",
                    "exercise_title": "Bench Press (Barbell)",
                    "set_order": 1,
                    "set_type": "warmup",
                    "weight_kg": 43.09,
                    "reps": 10,
                    "performed_at": (NOW - timedelta(minutes=45)).isoformat(),
                },
                {
                    "id": "set-uuid-2",
                    "exercise_id": "ex_bench_press",
                    "exercise_title": "Bench Press (Barbell)",
                    "set_order": 2,
                    "set_type": "normal",
                    "weight_kg": 83.91,
                    "reps": 9,
                    "rpe": 8.5,
                    "performed_at": (NOW - timedelta(minutes=38)).isoformat(),
                },
            ],
            "checkin": {
                "effort_0_10": 7.5,
                "notes": "Shoulder felt great",
                "pain_scores": {},
            },
        }
        body = json.dumps(workout_payload).encode()

        with (
            patch(
                "trainer.mobile_api.StateStore",
                lambda d, a, **kw: FakeStateStore(state),
            ),
            patch("trainer.state_store.active_concerns", return_value=[]),
            patch("trainer.settings.get", return_value=None),
        ):
            res1 = mobile_api.record_lift_workout(db, "alex", body, now=NOW)
            self.assertEqual(res1["status"], "recorded")
            self.assertFalse(res1["duplicate"])
            self.assertEqual(res1["workout_id"], "workout-lift-uuid-2001")
            self.assertEqual(res1["sets_saved"], 2)
            self.assertTrue(res1["checkin_recorded"])
            self.assertIsNone(res1["urgent"])

            # Retry with same workout_id is idempotent
            res2 = mobile_api.record_lift_workout(db, "alex", body, now=NOW)
            self.assertTrue(res2["duplicate"])
            self.assertEqual(res2["sets_saved"], 2)

            # A symptom in the workout note is answered without any check-in.
            urgent_payload = {
                **workout_payload,
                "client_id": "client-lift-urgent-1",
                "workout_id": "workout-lift-uuid-2009",
                "notes": "Chest got tight on the last set",
                "checkin": None,
            }
            res3 = mobile_api.record_lift_workout(
                db, "alex", json.dumps(urgent_payload).encode(), now=NOW
            )
            self.assertEqual(res3["urgent"]["level"], "emergency")

            # Inline check-in already answered -> not pending in /v1/checkins/pending!
            pending = mobile_api.read_pending_checkins(db, "alex", now=NOW)
            self.assertEqual(pending["items"], [])

            # Overlapping Apple Watch strength workout later merges without creating a duplicate prompt
            state["workouts"].append(
                {
                    "source": "apple_health",
                    "external_id": "hk-strength-99",
                    "workout_type": "Traditional Strength Training",
                    "start_time": NOW - timedelta(minutes=50),
                    "end_time": NOW - timedelta(minutes=1),
                    "duration_min": 49.0,
                    "avg_heart_rate_bpm": 124.0,
                    "effort_score_estimated": 7.0,
                    "effort_score_user": None,
                    "notes": None,
                }
            )
            pending_after_watch = mobile_api.read_pending_checkins(
                db, "alex", now=NOW + timedelta(minutes=10)
            )
            self.assertEqual(pending_after_watch["items"], [])
            review = state["bot_state"][post_workout_review.STATE_KEY]
            sessions = list(review["sessions"].values())
            self.assertEqual(len(sessions), 1)
            self.assertIn("opentrainer:workout-lift-uuid-2001", sessions[0]["aliases"])
            self.assertIn("apple_health:hk-strength-99", sessions[0]["aliases"])
            self.assertEqual(sessions[0]["review_status"], "ready_for_coach_review")

    def test_post_lift_workout_with_loaded_concern_advances_to_next_morning(self):
        state = self._base_state()
        db = LiftFakeDB(state)
        concerns = [
            {
                "id": "left-shoulder",
                "concern_id": "left-shoulder",
                "canonical_region": "shoulder_anterior",
                "region": "shoulder_anterior",
                "side": "left",
                "phase": "rebuild",
                "status": "active",
                "pain_limit": 2,
                "loads": {"joint_stress_points": ["shoulder_anterior"]},
            }
        ]
        body = json.dumps(
            {
                "client_id": "client-lift-uuid-1002",
                "workout_id": "workout-lift-uuid-2002",
                "title": "Upper B",
                "start_time": (NOW - timedelta(minutes=40)).isoformat(),
                "end_time": NOW.isoformat(),
                "sets": [
                    {
                        "id": "set-uuid-10",
                        "exercise_id": "ex_bench_press",
                        "exercise_title": "Bench Press (Barbell)",
                        "set_order": 1,
                        "set_type": "normal",
                        "weight_kg": 80.0,
                        "reps": 8,
                    }
                ],
                "checkin": {
                    "effort_0_10": 6.5,
                    "notes": "Mild tightness",
                    "pain_scores": {"left-shoulder": 1.0},
                },
            }
        ).encode()

        with (
            patch(
                "trainer.mobile_api.StateStore",
                lambda d, a, **kw: FakeStateStore(state),
            ),
            patch("trainer.state_store.active_concerns", return_value=concerns),
            patch("trainer.settings.get", return_value=None),
        ):
            res = mobile_api.record_lift_workout(db, "alex", body, now=NOW)
        self.assertTrue(res["checkin_recorded"])
        review = state["bot_state"][post_workout_review.STATE_KEY]
        session = next(iter(review["sessions"].values()))
        self.assertEqual(session["review_status"], "awaiting_next_morning_feedback")
        self.assertEqual(session["feedback"][0]["pain_scores"], {"left-shoulder": 1.0})

    def test_post_lift_workout_validation_rejects_invalid_payloads(self):
        state = self._base_state()
        app = create_app(LiftFakeDB(state), TOKEN_HASH, "alex")
        base_set = {
            "id": "s1",
            "exercise_id": "ex_bench_press",
            "exercise_title": "Bench Press (Barbell)",
            "set_order": 1,
            "set_type": "normal",
            "weight_kg": 80.0,
            "reps": 8,
        }
        valid = {
            "client_id": "client-valid-1234",
            "workout_id": "workout-valid-1234",
            "title": "Upper",
            "start_time": (NOW - timedelta(minutes=30)).isoformat(),
            "end_time": NOW.isoformat(),
            "sets": [base_set],
        }
        bad_cases = [
            {**valid, "sets": []},
            {**valid, "sets": [{**base_set, "set_type": "invalid"}]},
            {**valid, "sets": [{**base_set, "rpe": 12.0}]},
            {**valid, "sets": [base_set, base_set]},
            {
                **valid,
                "start_time": NOW.isoformat(),
                "end_time": (NOW - timedelta(minutes=5)).isoformat(),
            },
        ]
        with patch("trainer.migrate.check"):
            for payload in bad_cases:
                status, _, _ = request(
                    app, payload, PATH_INFO="/v1/lifts/workouts", REQUEST_METHOD="POST"
                )
                self.assertEqual(status, 422)

    def test_get_lifts_history_all_and_filtered_by_exercise_id_computes_1rm(self):
        state = self._base_state()
        state["workouts"].append(
            {
                "source": "opentrainer",
                "external_id": "ot-w2",
                "workout_type": "Strength Training",
                "start_time": datetime(2026, 12, 20, 15, 0, tzinfo=UTC),
                "end_time": datetime(2026, 12, 20, 15, 50, tzinfo=UTC),
                "duration_min": 50.0,
                "notes": "Upper A\nFelt great",
            }
        )
        state["lift_sets"].extend(
            [
                {
                    "source": "opentrainer",
                    "external_id": "ot-s1",
                    "workout_external_id": "ot-w2",
                    "exercise_id": "ex_bench_press",
                    "exercise_title": "Bench Press (Barbell)",
                    "weight_kg": 60.0,
                    "reps": 10,
                    "rpe": None,
                    "set_type": "warmup",
                    "set_order": 1,
                    "performed_at": datetime(2026, 12, 20, 15, 5, tzinfo=UTC),
                },
                {
                    "source": "opentrainer",
                    "external_id": "ot-s2",
                    "workout_external_id": "ot-w2",
                    "exercise_id": "ex_bench_press",
                    "exercise_title": "Bench Press (Barbell)",
                    "weight_kg": 90.0,
                    "reps": 5,
                    "rpe": 8.5,
                    "set_type": "normal",
                    "set_order": 2,
                    "performed_at": datetime(2026, 12, 20, 15, 12, tzinfo=UTC),
                },
            ]
        )
        app = create_app(LiftFakeDB(state), TOKEN_HASH, "alex")
        with (
            patch("trainer.migrate.check"),
            patch("trainer.settings.get", return_value=None),
        ):
            status, history, _ = request(
                app,
                b"",
                PATH_INFO="/v1/lifts/history",
                QUERY_STRING="limit=10",
                REQUEST_METHOD="GET",
            )
            self.assertEqual(status, 200)
            self.assertEqual(len(history["workouts"]), 2)
            newest = history["workouts"][0]
            self.assertEqual(newest["workout_id"], "ot-w2")
            self.assertEqual(newest["source"], "opentrainer")
            self.assertEqual(newest["title"], "Upper A")
            self.assertEqual(newest["total_sets"], 2)
            self.assertEqual(newest["working_sets"], 1)
            # Volume excludes warmups: 90 * 5 = 450 kg
            self.assertAlmostEqual(newest["total_volume_kg"], 450.0, places=2)

            bench_id = newest["exercises"][0]["exercise_id"]
            status2, ex_hist, _ = request(
                app,
                b"",
                PATH_INFO="/v1/lifts/history",
                QUERY_STRING=f"limit=10&exercise_id={bench_id}",
                REQUEST_METHOD="GET",
            )
            self.assertEqual(status2, 200)
            self.assertEqual(len(ex_hist["sessions"]), 2)
            # 90 * (1 + 5/30) = 105.0 kg vs 80 * (1 + 8/30) = 101.33 kg
            self.assertAlmostEqual(ex_hist["best_estimated_1rm_kg"], 105.0, places=2)
            self.assertAlmostEqual(ex_hist["best_weight_kg"], 90.0, places=2)

    def test_old_exercise_history_survives_thousands_of_newer_sets(self):
        state = self._base_state()
        start = datetime(2026, 12, 20, 15, 0, tzinfo=UTC)
        state["workouts"].append(
            {
                "source": "opentrainer",
                "external_id": "ot-big",
                "workout_type": "Strength Training",
                "start_time": start,
                "end_time": start + timedelta(hours=2),
                "duration_min": 120.0,
                "notes": "Squat volume",
            }
        )
        state["lift_sets"].extend(
            {
                "source": "opentrainer",
                "external_id": f"ot-big-{i}",
                "workout_external_id": "ot-big",
                "exercise_id": "ex_barbell_squat",
                "exercise_title": "Squat (Barbell)",
                "weight_kg": 100.0,
                "reps": 5,
                "rpe": 8.0,
                "set_type": "normal",
                "set_order": i + 1,
                "performed_at": start + timedelta(seconds=i),
            }
            for i in range(4100)
        )
        db = LiftFakeDB(state)
        with (
            patch("trainer.state_store.active_concerns", return_value=[]),
            patch("trainer.settings.get", return_value=None),
        ):
            exercises = {
                e["id"]: e for e in mobile_api.read_exercises(db, "alex")["exercises"]
            }
            history = mobile_api.read_lifts_history(
                db, "alex", exercise_id="ex_bench_press"
            )
        self.assertEqual(
            exercises["ex_bench_press"]["last_performed"]["date"], "2026-12-18"
        )
        self.assertEqual(
            len(exercises["ex_barbell_squat"]["last_performed"]["sets"]), 4100
        )
        self.assertEqual([s["workout_id"] for s in history["sessions"]], ["hevy-w1"])
        self.assertAlmostEqual(
            history["best_estimated_1rm_kg"], 80 * (1 + 8 / 30), places=2
        )
        self.assertEqual(history["best_weight_kg"], 80.0)

    def test_generalized_readers_support_opentrainer_source(self):
        rows = [
            {
                "source": "apple_health",
                "external_id": "hk-1",
                "workout_type": "Traditional Strength Training",
                "start_time": NOW - timedelta(minutes=50),
                "end_time": NOW,
                "duration_min": 50.0,
            },
            {
                "source": "opentrainer",
                "external_id": "ot-1",
                "workout_type": "Strength Training",
                "start_time": NOW - timedelta(minutes=52),
                "end_time": NOW,
                "duration_min": 52.0,
            },
        ]
        sets = [
            {
                "source": "opentrainer",
                "external_id": "ot-s1",
                "workout_external_id": "ot-1",
                "exercise_id": "ex_barbell_squat",
                "exercise_title": "Squat (Barbell)",
                "weight_kg": 100.0,
                "reps": 5,
                "rpe": 8.0,
                "set_type": "normal",
                "set_order": 1,
                "performed_at": NOW - timedelta(minutes=40),
            }
        ]
        grouped = trainer_metrics.group_workouts(rows, sets)
        self.assertEqual(len(grouped), 1)
        self.assertEqual(grouped[0]["source"], "opentrainer")
        self.assertEqual(len(grouped[0]["sets"]), 1)
        self.assertEqual(len(grouped[0]["sources"]), 2)

        session = {"aliases": ["opentrainer:ot-1", "apple_health:hk-1"]}
        self.assertTrue(post_workout_review.has_hevy(session))
        self.assertEqual(
            post_workout_review.session_titles(
                session, {("opentrainer", "ot-1"): {"Squat (Barbell)"}}
            ),
            {"Squat (Barbell)"},
        )

        record = {"concern_id": "knee", "phase_since": "2026-12-01"}
        review_state = {
            "sessions": {
                "s1": {
                    "id": "s1",
                    "kind": "lift",
                    "local_day": "2026-12-21",
                    "aliases": ["apple_health:hk-1", "opentrainer:ot-1"],
                    "tracked_concerns": [
                        {
                            "concern_id": "knee",
                            "phase": "rebuild",
                            "loaded_exercises": ["ex_barbell_squat"],
                        }
                    ],
                    "feedback": [],
                }
            }
        }
        evidence = injury_phases.checkin_evidence(record, review_state)
        self.assertEqual(evidence[0]["workout_ref"], "workout:opentrainer:ot-1")
        self.assertTrue(evidence[0]["citable"])

    def test_runs_history_and_nutrition_today_and_food_logging(self):
        state = self._base_state()
        state["workouts"].append(
            {
                "source": "apple_health",
                "external_id": "run-hist-1",
                "workout_type": "Running",
                "start_time": NOW - timedelta(hours=3),
                "end_time": NOW - timedelta(hours=2, minutes=30),
                "duration_min": 30.0,
                "distance_meters": 5200.0,
                "avg_heart_rate_bpm": 144.0,
                "effort_score_user": 5.0,
                "effort_score_estimated": 5.5,
                "notes": "Easy Aerobic Run",
            }
        )
        state["food_portions"] = [
            {
                "id": 1,
                "name": "Whey Shake",
                "portion": "1 scoop",
                "nutrients": {"protein_g": 25.0, "kcal": 130.0},
                "tolerance": 0.1,
                "source": "label",
            }
        ]
        state["food_logs"] = []
        state["bot_state"]["bodyweight_v1"] = {
            "entries": {
                "2026-12-20": {
                    "weight_kg": 81.65,
                    "weight_lb": 180.0,
                    "source": "ios_app",
                    "message_id": "app:bw-1",
                }
            }
        }
        app = create_app(LiftFakeDB(state), TOKEN_HASH, "alex")
        with (
            patch("trainer.migrate.check"),
            patch("trainer.settings.get", return_value=None),
        ):
            status_r, runs_payload, _ = request(
                app,
                b"",
                PATH_INFO="/v1/runs/history",
                QUERY_STRING="limit=10",
                REQUEST_METHOD="GET",
            )
            self.assertEqual(status_r, 200)
            self.assertEqual(len(runs_payload["runs"]), 1)
            self.assertEqual(runs_payload["runs"][0]["title"], "Easy Aerobic Run")
            self.assertEqual(runs_payload["runs"][0]["distance_meters"], 5200.0)

            # Log saved portion (2 scoops = 50g protein) + quick estimate
            res_p = mobile_api.record_food_log(
                LiftFakeDB(state),
                "alex",
                json.dumps(
                    {
                        "client_id": "food-client-1001",
                        "portion_id": 1,
                        "amount": 2,
                        "local_date": "2026-12-21",
                    }
                ).encode(),
                now=NOW,
            )
            self.assertFalse(res_p["duplicate"])
            self.assertEqual(res_p["protein_g"], 50.0)

            res_dup = mobile_api.record_food_log(
                LiftFakeDB(state),
                "alex",
                json.dumps(
                    {
                        "client_id": "food-client-1001",
                        "portion_id": 1,
                        "amount": 2,
                        "local_date": "2026-12-21",
                    }
                ).encode(),
                now=NOW,
            )
            self.assertTrue(res_dup["duplicate"])

            res_est = mobile_api.record_food_log(
                LiftFakeDB(state),
                "alex",
                json.dumps(
                    {
                        "client_id": "food-client-1002",
                        "item": "Grilled Chicken Bowl",
                        "protein_g": 45,
                        "kcal": 620,
                        "local_date": "2026-12-21",
                    }
                ).encode(),
                now=NOW,
            )
            self.assertFalse(res_est["duplicate"])

            today_nut = mobile_api.read_nutrition_today(
                LiftFakeDB(state), "alex", now=NOW
            )
            self.assertEqual(today_nut["local_date"], "2026-12-21")
            self.assertEqual(len(today_nut["items"]), 2)
            self.assertAlmostEqual(today_nut["protein_g"]["best"], 95.0, places=1)
            self.assertEqual(today_nut["target_protein_g"], 145)
            self.assertEqual(len(today_nut["portions"]), 1)

            # Free-text dictated daily diet blurb (idempotent, appears in today's blurbs)
            with patch(
                "trainer.mobile_api.StateStore",
                lambda d, a, **kw: FakeStateStore(state),
            ):
                b1 = mobile_api.record_food_log(
                    LiftFakeDB(state),
                    "alex",
                    json.dumps(
                        {
                            "client_id": "food-blurb-1001",
                            "local_date": "2026-12-21",
                            "text": "3 eggs and sourdough toast for breakfast, salmon and rice for dinner",
                        }
                    ).encode(),
                    now=NOW,
                )
                b2 = mobile_api.record_food_log(
                    LiftFakeDB(state),
                    "alex",
                    json.dumps(
                        {
                            "client_id": "food-blurb-1001",
                            "local_date": "2026-12-21",
                            "text": "3 eggs and sourdough toast for breakfast, salmon and rice for dinner",
                        }
                    ).encode(),
                    now=NOW,
                )
            self.assertFalse(b1["duplicate"])
            self.assertEqual(b1["kind"], "blurb")
            self.assertTrue(b2["duplicate"])
            today_after = mobile_api.read_nutrition_today(
                LiftFakeDB(state), "alex", now=NOW
            )
            self.assertEqual(len(today_after["blurbs"]), 1)
            self.assertIn("sourdough toast", today_after["blurbs"][0]["text"])


if __name__ == "__main__":
    unittest.main()
