"""Integration tests for GET /v1/metrics/overview and trainer query metrics parity (M4)."""

from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
import json
import re
import unittest
from unittest.mock import patch

from tests.test_health_upload import TOKEN_HASH, request
from trainer import metrics_overview, mobile_api, post_workout_review, trainer_queries
from trainer.server import create_app

UTC = timezone.utc
NOW = datetime(2026, 12, 24, 18, 0, tzinfo=UTC)


class MetricsFakeCursor:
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

        if "set transaction isolation" in q:
            return
        if "from athlete where athlete_id" in q:
            self._one = self.state.get("athlete")
        elif "from health_upload_receipt" in q:
            self._one = {"latest_generated_at": None}
        elif "from sync_run" in q:
            self._rows = []
        elif "from workout" in q:
            since = params[1]
            self._rows = [
                w for w in self.state.get("workouts", []) if w["start_time"] >= since
            ]
        elif "from lift_set" in q:
            sources = set(params[1])
            self._rows = [
                s for s in self.state.get("lift_sets", []) if s["source"] in sources
            ]
        elif "from daily_metrics" in q:
            since = params[1]
            self._rows = [
                d for d in self.state.get("daily_metrics", []) if d["date"] >= since
            ]
        elif "from food_log" in q:
            since = params[1]
            self._rows = [
                f for f in self.state.get("food_logs", []) if f["local_date"] >= since
            ]
        elif q.startswith("update athlete set"):
            columns = re.findall(r"(\w+)=%s", q.split(" where ")[0])
            self.state["athlete"].update(zip(columns, params[:-1], strict=True))
            self._one = {k: self.state["athlete"].get(k) for k in ("dob", "sex")}
        elif "from bot_state" in q:
            key = params[0]
            val = self.state.get("bot_state", {}).get(key)
            self._one = {"value": val} if val is not None else None

    def fetchone(self):
        return self._one

    def fetchall(self):
        return list(self._rows)


class MetricsFakeConn:
    def __init__(self, state):
        self.state = state

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def cursor(self, cursor_factory=None):
        return MetricsFakeCursor(self.state)


class MetricsFakeDB:
    def __init__(self, state):
        self.state = state

    @contextmanager
    def get_cursor(self):
        yield MetricsFakeCursor(self.state)

    def get_connection(self):
        return MetricsFakeConn(self.state)


def make_populated_state(days: int = 90) -> dict:
    today = NOW.date()
    workouts = []
    lift_sets = []
    daily = []
    food = []

    # Historical peak bench 180d ago: 245 lb (~111.13 kg) x 1
    lift_sets.append(
        {
            "source": "opentrainer",
            "external_id": "s-peak-bench",
            "workout_external_id": "w-peak",
            "exercise_id": "ex_bench_press",
            "exercise_title": "Bench Press (Barbell)",
            "weight_kg": 111.13,
            "reps": 1,
            "rpe": 10.0,
            "set_type": "normal",
            "set_order": 1,
            "performed_at": NOW - timedelta(days=180),
        }
    )

    for i in range(days):
        d = today - timedelta(days=days - 1 - i)
        ts = datetime(d.year, d.month, d.day, 15, 0, tzinfo=UTC)
        daily.append(
            {
                "date": d,
                "resting_hr_bpm": 50.0 + (i % 3),
                "hrv_sdnn_ms": 62.0 + (i % 7),
                "vo2_max": 52.8 if i % 7 == 0 else None,
                "weight_kg": 81.5 + i * 0.005,
                "sleep_hours": 7.6,
            }
        )
        food.append(
            {
                "local_date": d,
                "nutrients": {"protein_g": 175.0, "kcal": 2650.0},
                "tolerance": 0.10,
            }
        )
        if i % 3 == 0:
            wid = f"lift-{i}"
            workouts.append(
                {
                    "source": "opentrainer",
                    "external_id": wid,
                    "workout_type": "Traditional Strength Training",
                    "start_time": ts,
                    "end_time": ts + timedelta(minutes=55),
                    "duration_min": 55.0,
                    "distance_meters": None,
                    "active_kcal": 340.0,
                    "avg_heart_rate_bpm": 118.0,
                    "effort_score_user": 7.0,
                    "effort_score_estimated": None,
                }
            )
            prog = (i / max(days - 1, 1)) * 10.0
            for idx, (eid, title, base_kg, reps) in enumerate(
                (
                    ("ex_bench_press", "Bench Press (Barbell)", 78.0 + prog, 6),
                    ("ex_barbell_squat", "Squat (Barbell)", 110.0 + prog * 1.4, 5),
                    (
                        "ex_barbell_deadlift",
                        "Deadlift (Barbell)",
                        145.0 + prog * 1.5,
                        5,
                    ),
                    ("ex_pull_up", "Pull Up", 5.0 + prog * 0.5, 8),
                    (
                        "ex_overhead_press",
                        "Overhead Press (Barbell)",
                        50.0 + prog * 0.5,
                        6,
                    ),
                )
            ):
                lift_sets.append(
                    {
                        "source": "opentrainer",
                        "external_id": f"{wid}-{idx}",
                        "workout_external_id": wid,
                        "exercise_id": eid,
                        "exercise_title": title,
                        "weight_kg": round(base_kg, 2),
                        "reps": reps,
                        "rpe": 8.0,
                        "set_type": "normal",
                        "set_order": idx + 1,
                        "performed_at": ts,
                    }
                )
        elif i % 3 == 1:
            wid = f"run-{i}"
            workouts.append(
                {
                    "source": "apple_health",
                    "external_id": wid,
                    "workout_type": "Running",
                    "start_time": ts,
                    "end_time": ts + timedelta(minutes=34),
                    "duration_min": 34.0,
                    "distance_meters": 6000.0,
                    "active_kcal": 430.0,
                    "avg_heart_rate_bpm": round(154.0 - (i / max(days, 1)) * 8.0, 1),
                    "effort_score_user": 6.0,
                    "effort_score_estimated": 6.0,
                }
            )

    return {
        "athlete": {
            "athlete_id": "demo",
            "name": "Demo",
            "dob": date(1999, 6, 15),
            "sex": "male",
            "height_cm": 180.0,
            "home_tz": "America/Los_Angeles",
            "current_tz": "America/Los_Angeles",
            "unit_pref": "imperial",
        },
        "workouts": workouts,
        "lift_sets": lift_sets,
        "daily_metrics": daily,
        "food_logs": food,
        "bot_state": {},
    }


class MetricsAPITests(unittest.TestCase):
    def _app(self, state):
        return create_app(
            db=MetricsFakeDB(state), token_hash=TOKEN_HASH, athlete="demo"
        )

    def _get(self, app, path_with_qs, *, token="default"):
        path, _, qs = path_with_qs.partition("?")
        overrides = {
            "PATH_INFO": path,
            "QUERY_STRING": qs,
            "REQUEST_METHOD": "GET",
        }
        if token is None:
            overrides["HTTP_AUTHORIZATION"] = ""
        elif token != "default":
            overrides["HTTP_AUTHORIZATION"] = "Bearer " + token
        status, body, headers = request(app, b"", **overrides)
        return status, headers, body

    def test_requires_bearer_auth_and_sets_no_store(self):
        app = self._app(make_populated_state(30))
        with patch("trainer.server.migrate.check"):
            status, headers, _ = self._get(app, "/v1/metrics/overview", token=None)
            self.assertEqual(status, 401)
            self.assertEqual(headers.get("Cache-Control"), "no-store")

            status_bad, _, _ = self._get(app, "/v1/metrics/overview", token="wrong")
            self.assertEqual(status_bad, 401)

    def test_status_advertises_metrics_capability(self):
        app = self._app(make_populated_state(30))
        with (
            patch("trainer.server.migrate.check"),
            patch.dict("os.environ", {"TRAINER_ATHLETE_ID": "demo"}),
        ):
            status, headers, body = self._get(app, "/v1/status")
            self.assertEqual(status, 200)
            self.assertEqual(headers.get("Cache-Control"), "no-store")
            self.assertTrue(body["capabilities"]["metrics"])

    def test_query_param_validation_returns_422(self):
        app = self._app(make_populated_state(30))
        with patch("trainer.server.migrate.check"):
            for qs, err in (
                ("window=999d", "invalid_window"),
                ("baseline=bro_science", "invalid_baseline"),
                ("mode=alltime", "invalid_mode"),
            ):
                status, _, body = self._get(app, f"/v1/metrics/overview?{qs}")
                self.assertEqual(status, 422, qs)
                self.assertEqual(body["error"], err)

    def test_empty_athlete_account_returns_200_with_clean_calibrating_states(self):
        state = {
            "athlete": {
                "athlete_id": "demo",
                "name": "Demo",
                "dob": None,
                "sex": None,
                "height_cm": None,
                "home_tz": "America/Los_Angeles",
                "current_tz": "America/Los_Angeles",
                "unit_pref": "imperial",
            },
            "workouts": [],
            "lift_sets": [],
            "daily_metrics": [],
            "food_logs": [],
            "bot_state": {},
        }
        app = self._app(state)
        with patch("trainer.server.migrate.check"):
            status, headers, body = self._get(app, "/v1/metrics/overview")
            self.assertEqual(status, 200)
            self.assertEqual(headers.get("Cache-Control"), "no-store")
            self.assertEqual(body["summary"]["acwr_zone"], "calibrating")
            self.assertEqual(body["benchmarks"]["status"], "missing_profile")
            self.assertEqual(len(body["spider"]["axes"]), 6)
            self.assertEqual(body["aerobic_series"]["runs"], [])

    def test_all_three_baselines_produce_ordered_percentiles(self):
        state = make_populated_state(90)
        db = MetricsFakeDB(state)
        p_gen = mobile_api.read_metrics_overview(
            db, "demo", baseline="general_pop", now=NOW
        )
        p_tr = mobile_api.read_metrics_overview(db, "demo", baseline="trained", now=NOW)
        p_opl = mobile_api.read_metrics_overview(
            db, "demo", baseline="openpowerlifting", now=NOW
        )

        bench_gen = next(
            r for r in p_gen["benchmarks"]["lifts"] if r["anchor"] == "bench"
        )["percentile"]
        bench_tr = next(
            r for r in p_tr["benchmarks"]["lifts"] if r["anchor"] == "bench"
        )["percentile"]
        bench_opl = next(
            r for r in p_opl["benchmarks"]["lifts"] if r["anchor"] == "bench"
        )["percentile"]
        self.assertGreater(bench_gen, bench_tr)
        self.assertGreater(bench_tr, bench_opl)

    def test_current_vs_peak_mode_switching(self):
        state = make_populated_state(90)
        db = MetricsFakeDB(state)
        cur = mobile_api.read_metrics_overview(db, "demo", mode="current", now=NOW)
        peak = mobile_api.read_metrics_overview(db, "demo", mode="peak", now=NOW)
        # Historical peak bench was 111.13 kg 180d ago; current 42d bench is ~88 * 1.267 ~ 111.5? Wait check!
        # Let's make sure the test checks peak >= current and that historical peak is exposed distinctly
        b_cur = next(r for r in cur["benchmarks"]["lifts"] if r["anchor"] == "bench")
        b_peak = next(r for r in peak["benchmarks"]["lifts"] if r["anchor"] == "bench")
        self.assertGreaterEqual(b_peak["selected_e1rm_kg"], b_cur["selected_e1rm_kg"])
        self.assertEqual(b_cur["peak_e1rm_kg"], b_peak["peak_e1rm_kg"])

    def test_current_vs_peak_mode_distinct_when_current_below_peak(self):
        state = make_populated_state(45)
        # Replace peak bench with 130 kg 180d ago so it clearly exceeds current (~106 kg)
        state["lift_sets"][0]["weight_kg"] = 130.0
        db = MetricsFakeDB(state)
        cur = mobile_api.read_metrics_overview(db, "demo", mode="current", now=NOW)
        peak = mobile_api.read_metrics_overview(db, "demo", mode="peak", now=NOW)
        b_cur = next(r for r in cur["benchmarks"]["lifts"] if r["anchor"] == "bench")
        b_peak = next(r for r in peak["benchmarks"]["lifts"] if r["anchor"] == "bench")
        self.assertLess(b_cur["selected_e1rm_kg"], b_peak["selected_e1rm_kg"])
        self.assertLess(b_cur["percentile"], b_peak["percentile"])

    def test_relative_strength_change_removes_bodyweight_gain(self):
        today = NOW.date()
        report = {
            "exercises": {
                "a": {"status": "active", "progression_60d_pct": 10.0},
                "stale": {"status": "stale", "progression_60d_pct": -50.0},
            }
        }
        change = metrics_overview._relative_strength_change
        flat = {today: 80.0, today - timedelta(days=60): 80.0}
        self.assertEqual(change(report, flat, today), 10.0)
        gained = {today: 88.0, today - timedelta(days=60): 80.0}
        self.assertAlmostEqual(change(report, gained, today), 3.2, delta=0.1)
        self.assertIsNone(change(report, {today: 80.0}, today))

    def test_365_day_dense_payload_under_150kb(self):
        state = make_populated_state(365)
        db = MetricsFakeDB(state)
        payload = mobile_api.read_metrics_overview(db, "demo", window="365d", now=NOW)
        encoded = json.dumps(payload).encode("utf-8")
        self.assertLess(
            len(encoded),
            150 * 1024,
            f"365d payload too large: {len(encoded) / 1024:.1f} KB",
        )
        self.assertGreaterEqual(len(payload["load_series"]["daily"]), 180)
        self.assertEqual(
            payload["load_series"]["daily"][-1]["date"], NOW.date().isoformat()
        )

    def test_cli_trainer_query_metrics_matches_api_identically(self):
        state = make_populated_state(90)
        db = MetricsFakeDB(state)
        api_out = mobile_api.read_metrics_overview(
            db,
            "demo",
            window="90d",
            baseline="openpowerlifting",
            mode="current",
            now=NOW,
        )
        cli_out = trainer_queries.TrainerQueries(db, "demo").query(
            "metrics", days=90, baseline="openpowerlifting", mode="current", now=NOW
        )
        self.assertEqual(cli_out["query"], "metrics")
        self.assertEqual(cli_out["data"]["summary"], api_out["summary"])
        self.assertEqual(cli_out["data"]["spider"], api_out["spider"])
        self.assertEqual(cli_out["data"]["benchmarks"], api_out["benchmarks"])
        self.assertEqual(
            cli_out["data"]["load_series"]["current"], api_out["load_series"]["current"]
        )

    def test_dob_1999_06_15_maps_to_24_39_and_vo2_20_29_in_overview(self):
        state = make_populated_state(90)
        db = MetricsFakeDB(state)
        out = mobile_api.read_metrics_overview(db, "demo", window="90d", now=NOW)
        self.assertEqual(out["benchmarks"]["profile"]["age"], 27)
        self.assertEqual(out["benchmarks"]["profile"]["age_bracket"], "24-39")
        self.assertEqual(out["benchmarks"]["vo2_max"]["age_bracket"], "20-29")
        self.assertEqual(out["benchmarks"]["vo2_max"]["status"], "ok")

    def test_missing_birthday_hides_percentiles_until_a_birth_year_is_saved(self):
        state = make_populated_state(90)
        state["athlete"]["dob"] = None
        db = MetricsFakeDB(state)
        out = mobile_api.read_metrics_overview(db, "demo", window="90d", now=NOW)
        bench = out["benchmarks"]
        self.assertEqual(bench["status"], "missing_profile")
        self.assertEqual(bench["missing_fields"], ["age"])
        self.assertEqual(
            out["summary"]["data_coverage"]["profile_missing_fields"], ["age"]
        )
        self.assertIsNone(out["summary"]["composite_strength_percentile"])
        self.assertIsNone(out["summary"]["dots_openpl_percentile"])
        self.assertIsNotNone(out["summary"]["dots"])
        self.assertTrue(all(r["percentile"] is None for r in bench["lifts"]))
        self.assertTrue(all(r["selected_e1rm_kg"] for r in bench["lifts"]))
        self.assertTrue(
            all(a["current_strength_score"] is None for a in out["spider"]["axes"])
        )
        self.assertIsNotNone(out["load_series"]["current"]["weekly_total_au"])

        app = self._app(state)
        with patch("trainer.server.migrate.check"):
            status, _, _ = request(
                app,
                {"birth_year": 1999},
                PATH_INFO="/v1/profile",
                REQUEST_METHOD="POST",
            )
        self.assertEqual(status, 200)
        self.assertEqual(state["athlete"]["dob"], date(1999, 7, 1))
        out = mobile_api.read_metrics_overview(db, "demo", window="90d", now=NOW)
        self.assertEqual(out["benchmarks"]["status"], "ok")
        self.assertIsNotNone(out["summary"]["composite_strength_percentile"])
        self.assertIsNotNone(out["summary"]["dots_openpl_percentile"])
        self.assertTrue(
            any(a["current_strength_score"] is not None for a in out["spider"]["axes"])
        )

    def test_checkin_effort_reply_on_a_session_is_used_for_load(self):
        state = make_populated_state(30)
        run = next(w for w in state["workouts"] if w["source"] == "apple_health")
        run.update(effort_score_user=None, effort_score_estimated=None)
        db = MetricsFakeDB(state)
        before = mobile_api.read_metrics_overview(db, "demo", window="30d", now=NOW)
        state["bot_state"][post_workout_review.STATE_KEY] = {
            "sessions": {
                "s1": {
                    "aliases": [f"apple_health:{run['external_id']}"],
                    "feedback": [{"effort_0_10": 7}],
                }
            }
        }
        after = mobile_api.read_metrics_overview(db, "demo", window="30d", now=NOW)
        self.assertLess(
            after["load_series"]["effort_coverage"]["imputed_pct"],
            before["load_series"]["effort_coverage"]["imputed_pct"],
        )


if __name__ == "__main__":
    unittest.main()
