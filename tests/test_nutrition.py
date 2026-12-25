"""Protein ranges, the weekly target and the food library.

The pure math runs everywhere. Writes and the query run against real Postgres when
STATE_STORE_TEST_DATABASE_URL (CI) or TRAINER_TEST_DATABASE_URL (local) is set;
never point either at Neon.
"""

from datetime import date, datetime, timedelta, timezone
import json
import os
import unittest
import uuid

from trainer import nutrition
from trainer.nutrition import (
    NutritionError,
    average,
    combine,
    day_summary,
    protein_target_rule,
    summarize,
    weekly_target,
)

TODAY = date(2026, 12, 17)  # a Thursday
RULE = protein_target_rule({})


def row(protein, tolerance=0.10, status="confirmed", kcal=None, day=TODAY, rid=1):
    nutrients = {"protein_g": protein}
    if kcal is not None:
        nutrients["kcal"] = kcal
    return {
        "id": rid,
        "local_date": day,
        "nutrients": nutrients,
        "tolerance": tolerance,
        "status": status,
    }


def weights(avg_lb, start, end):
    out, day = {}, start
    while day <= end:
        out[day] = avg_lb
        day += timedelta(days=1)
    return out


class RangeTests(unittest.TestCase):
    def test_item_errors_combine_as_independent(self):
        items = [row(40), row(40), row(40, tolerance=0.25)]
        total = combine(items, "protein_g")
        self.assertEqual(total["best"], 120.0)
        # sqrt(4^2 + 4^2 + 10^2) = 11.5, narrower than adding the ranges (18).
        self.assertEqual((total["low"], total["high"]), (108.5, 131.5))
        self.assertLess(total["high"] - total["low"], 2 * 18)

    def test_no_items_is_unknown_and_missing_nutrient_counts_zero(self):
        self.assertIsNone(combine([], "protein_g"))
        self.assertEqual(combine([row(30)], "kcal")["best"], 0.0)

    def test_low_end_never_below_zero(self):
        self.assertGreaterEqual(
            combine([row(2, 0.99), row(1, 0.99)], "protein_g")["low"], 0
        )

    def test_average_of_known_days_only(self):
        a = {"best": 100.0, "low": 90.0, "high": 110.0}
        b = {"best": 140.0, "low": 130.0, "high": 150.0}
        avg = average([a, None, b])
        self.assertEqual(avg["days"], 2)
        self.assertEqual(avg["best"], 120.0)
        self.assertEqual((avg["low"], avg["high"]), (112.9, 127.1))


class TargetTests(unittest.TestCase):
    def test_target_from_last_weeks_average_rounded_to_5g(self):
        # Week of Mon Dec 14: average of Dec 7-13 is 196 lb -> 0.8 x 196 = 156.8 -> 155.
        w = weights(196.0, date(2026, 12, 7), date(2026, 12, 13))
        t = weekly_target(w, TODAY, RULE)
        self.assertEqual((t["week_start"], t["target_g"]), ("2026-12-14", 155))
        self.assertIsNone(t["kept_from_week"])
        # Same every day of the week.
        self.assertEqual(weekly_target(w, date(2026, 12, 20), RULE)["target_g"], 155)

    def test_target_changes_with_a_new_weeks_average(self):
        w = weights(196.0, date(2026, 12, 7), date(2026, 12, 13))
        w.update(weights(203.0, date(2026, 12, 14), date(2026, 12, 20)))
        self.assertEqual(weekly_target(w, date(2026, 12, 21), RULE)["target_g"], 160)

    def test_too_few_weigh_ins_keeps_the_previous_weeks_target(self):
        w = weights(196.0, date(2026, 11, 30), date(2026, 12, 6))
        w.update({date(2026, 12, 8): 199.0, date(2026, 12, 10): 199.0})  # 2 of 7
        t = weekly_target(w, TODAY, RULE)
        self.assertEqual(t["target_g"], 155)
        self.assertEqual(t["kept_from_week"], "2026-12-07")

    def test_no_weight_at_all_means_no_target(self):
        t = weekly_target({}, TODAY, RULE)
        self.assertIsNone(t["target_g"])

    def test_saved_ratio_overrides_default_and_bad_values_fall_back(self):
        saved = protein_target_rule(
            {
                "protein_target": {
                    "g_per_lb": 1.0,
                    "set_on": "2027-01-04",
                    "reason": "cut",
                }
            }
        )
        self.assertEqual(
            (saved["g_per_lb"], saved["source"]), (1.0, "goal:protein_target")
        )
        for bad in (True, "0.8", 5, None):
            rule = protein_target_rule({"protein_target": {"g_per_lb": bad}})
            self.assertEqual(rule["source"], "default")


class DayTests(unittest.TestCase):
    target = {"target_g": 155}

    def test_unlogged_day_is_unknown_not_zero(self):
        s = day_summary(TODAY - timedelta(days=1), [], TODAY, self.target)
        self.assertIsNone(s["protein_g"])
        self.assertIsNone(s["hit"])
        self.assertFalse(s["logged"])

    def test_partial_today_is_not_short_yet(self):
        s = day_summary(TODAY, [row(60)], TODAY, self.target)
        self.assertTrue(s["partial"])
        self.assertIsNone(s["hit"])
        done = day_summary(TODAY, [row(100), row(100)], TODAY, self.target)
        self.assertTrue(done["hit"])  # already cleared, even if partial

    def test_best_estimate_clears_but_low_estimate_does_not_is_not_a_hit(self):
        day = TODAY - timedelta(days=1)
        s = day_summary(day, [row(80, 0.25), row(80, 0.25)], TODAY, self.target)
        self.assertGreater(s["protein_g"]["best"], 155)
        self.assertLess(s["protein_g"]["low"], 155)
        self.assertFalse(s["hit"])

    def test_estimated_items_are_counted(self):
        day = TODAY - timedelta(days=1)
        s = day_summary(
            day, [row(40), row(20, 0.25, status="estimated", rid=2)], TODAY, self.target
        )
        self.assertEqual((s["items"], s["estimated_items"]), (2, 1))

    def test_summary_lists_hits_short_and_unknown_days(self):
        w = weights(196.0, date(2026, 12, 7), date(2026, 12, 13))
        rows = [
            row(200, day=date(2026, 12, 14), rid=1),  # hit
            row(100, day=date(2026, 12, 15), rid=2),  # short
            row(50, day=TODAY, rid=3),  # partial
        ]
        out = summarize(rows, w, TODAY, 4, RULE)
        self.assertEqual(out["hit_days"], ["2026-12-14"])
        self.assertEqual(out["short_days"], ["2026-12-15"])
        self.assertEqual(out["unknown_days"], ["2026-12-16"])
        self.assertEqual(out["protein_target"]["target_g"], 155)
        self.assertEqual(out["seven_day_average"]["days_logged"], 2)
        self.assertEqual(len(out["days"]), 4)

    def test_seven_day_average_is_seven_complete_days_even_for_a_short_window(self):
        w = weights(196.0, date(2026, 11, 30), date(2026, 12, 13))
        rows = [row(150, day=TODAY - timedelta(days=i), rid=i) for i in range(1, 8)]
        out = summarize(rows, w, TODAY, 7, RULE)
        avg = out["seven_day_average"]
        self.assertEqual(avg["window"], ["2026-12-10", "2026-12-16"])
        self.assertEqual((avg["days_logged"], avg["protein_g"]["days"]), (7, 7))

    def test_logged_day_without_a_target_is_listed(self):
        out = summarize([row(100, day=TODAY - timedelta(days=1))], {}, TODAY, 3, RULE)
        self.assertEqual(out["no_target_days"], ["2026-12-16"])
        self.assertEqual(out["unknown_days"], ["2026-12-15"])


class ValidationTests(unittest.TestCase):
    def test_generic_entry_says_it_is_low_end(self):
        entry = nutrition.validate_portion(
            {
                "name": "trail mix",
                "portion": "1 oz",
                "nutrients": {"protein_g": 3.5, "kcal": 140},
                "source": "estimate",
                "generic": True,
            }
        )
        self.assertIn("low-end", entry["notes"])
        self.assertEqual(entry["tolerance"], 0.25)
        self.assertEqual(nutrition.portion_status(entry), "estimated")

    def test_bad_entries_and_logs_are_refused(self):
        good = {
            "name": "my shake",
            "portion": "1 scoop + 12 oz milk",
            "nutrients": {"protein_g": 37, "kcal": 300},
            "source": "label",
        }
        self.assertEqual(nutrition.validate_portion(good)["tolerance"], 0.10)
        for bad in (
            dict(good, source="guess"),
            dict(good, nutrients={"kcal": 300}),
            dict(good, nutrients={"protein_g": -1}),
            dict(good, nutrients={"protein_g": 30, "fiber_g": 2}),
            dict(good, tolerance=1.5),
            dict(good, name=" "),
        ):
            with self.assertRaises(NutritionError):
                nutrition.validate_portion(bad)
        log = {
            "local_date": "2026-12-17",
            "discord_message_id": "123",
            "words": "two shakes",
            "items": [{"item": "two shakes", "portion": "my shake", "amount": 2}],
        }
        nutrition.validate_log(log)
        for bad in (
            dict(log, discord_message_id="abc"),
            dict(log, items=[]),
            dict(log, items=[{"item": "x", "amount": 0, "portion": "my shake"}]),
            dict(log, items=[{"item": "burrito"}]),  # no portion and no estimate
            dict(
                log,
                items=[
                    {"item": "x", "portion": "my shake", "nutrients": {"protein_g": 1}}
                ],
            ),
        ):
            with self.assertRaises(NutritionError):
                nutrition.validate_log(bad)


class AppNoteTests(unittest.TestCase):
    def test_every_unlogged_note_is_listed_oldest_first_whatever_its_age(self):
        def note(mid, day, status="pending_parse"):
            return {
                "message_id": mid,
                "text": "rice and beans",
                "recorded_at": f"{day}T18:00:00+00:00",
                "status": status,
            }

        state = {
            "app_entries": {
                "2026-12-16": [note("app:new-note-1", "2026-12-16")],
                "2026-09-01": [
                    note("app:old-note-1", "2026-09-01"),
                    note("app:done-note-1", "2026-09-01", status="parsed"),
                ],
                "2026-11-30": [note("app:mid-note-1", "2026-11-30")],
            }
        }
        notes = nutrition.unlogged_app_notes(state)
        self.assertEqual(
            [(n["message_id"], n["local_date"]) for n in notes],
            [
                ("app:old-note-1", "2026-09-01"),
                ("app:mid-note-1", "2026-11-30"),
                ("app:new-note-1", "2026-12-16"),
            ],
        )
        self.assertEqual(nutrition.unlogged_app_notes(None), [])


class LogCorrectTests(unittest.TestCase):
    """Pure unit tests for correct_log so they run even without a Postgres test DB."""

    class FakeCursor:
        def __init__(self, portions, logs):
            self.portions = portions
            self.logs = logs
            self._result = []

        def execute(self, sql, params=()):
            q = " ".join(sql.split())
            if q.startswith("SELECT id, name, aliases, nutrients"):
                self._result = list(self.portions)
            elif q.startswith("SELECT id, local_date, item_index"):
                athlete, mid = params
                self._result = [
                    dict(r)
                    for r in self.logs
                    if r["athlete_id"] == athlete and r["discord_message_id"] == mid
                ]
                self._result.sort(key=lambda r: r["item_index"])
            elif q.startswith("DELETE FROM food_log"):
                athlete, mid = params
                self.logs[:] = [
                    r
                    for r in self.logs
                    if not (
                        r["athlete_id"] == athlete and r["discord_message_id"] == mid
                    )
                ]
                self._result = []
            elif q.startswith("INSERT INTO food_log"):
                (
                    athlete,
                    local_date,
                    mid,
                    item_index,
                    words,
                    item,
                    portion_id,
                    amount,
                    nutrients_json,
                    tolerance,
                    status,
                    history_json,
                ) = params
                self.logs.append(
                    {
                        "id": len(self.logs) + 100,
                        "athlete_id": athlete,
                        "local_date": local_date,
                        "discord_message_id": mid,
                        "item_index": item_index,
                        "words": words,
                        "item": item,
                        "portion_id": portion_id,
                        "amount": amount,
                        "nutrients": json.loads(nutrients_json),
                        "tolerance": tolerance,
                        "status": status,
                        "history": json.loads(history_json),
                    }
                )
                self._result = []
            else:
                raise AssertionError(f"unexpected SQL: {q}")

        def fetchall(self):
            return list(self._result)

    def test_correct_log_replaces_rows_and_preserves_history(self):
        now = datetime(2026, 12, 18, 5, 0, tzinfo=timezone.utc)
        portions = [
            {
                "id": 1,
                "name": "my shake",
                "aliases": ["usual shake"],
                "nutrients": {"protein_g": 40.0, "kcal": 300.0},
                "tolerance": 0.10,
                "source": "label",
                "generic": False,
            }
        ]
        logs = [
            {
                "id": 10,
                "athlete_id": "alex",
                "local_date": date(2026, 12, 16),
                "discord_message_id": "1001",
                "item_index": 0,
                "words": "two shakes and a burrito",
                "item": "burrito part 1",
                "portion_id": None,
                "amount": 1.0,
                "nutrients": {"protein_g": 20.0, "kcal": 200.0},
                "tolerance": 0.25,
                "status": "estimated",
                "history": [{"note": "prior_edit"}],
            },
            {
                "id": 11,
                "athlete_id": "alex",
                "local_date": date(2026, 12, 16),
                "discord_message_id": "1001",
                "item_index": 1,
                "words": "two shakes and a burrito",
                "item": "burrito part 2",
                "portion_id": None,
                "amount": 1.0,
                "nutrients": {"protein_g": 15.0, "kcal": 150.0},
                "tolerance": 0.25,
                "status": "estimated",
                "history": [],
            },
        ]
        c = self.FakeCursor(portions, logs)
        spec = {
            "local_date": "2026-12-16",
            "discord_message_id": "1001",
            "words": "two shakes and a burrito",
            "items": [
                {"item": "two shakes", "portion": "usual shake", "amount": 2},
                {
                    "item": "whole burrito filling",
                    "nutrients": {"protein_g": 80, "kcal": 700},
                    "tolerance": 0.35,
                },
            ],
        }
        res = nutrition.correct_log(c, "alex", spec, now)
        self.assertEqual(res["status"], "corrected")
        self.assertEqual(res["replaced_rows"], 2)
        self.assertEqual(len(logs), 2)
        self.assertEqual(logs[0]["status"], "confirmed")
        self.assertEqual(logs[0]["nutrients"]["protein_g"], 80.0)
        self.assertEqual(logs[1]["tolerance"], 0.35)
        self.assertEqual(len(logs[0]["history"]), 2)
        self.assertEqual(logs[0]["history"][0], {"note": "prior_edit"})
        self.assertEqual(len(logs[0]["history"][1]["items"]), 2)
        self.assertEqual(logs[1]["history"], [])

    def test_correct_log_rejects_unknown_message_and_unknown_portion_safely(self):
        now = datetime(2026, 12, 18, 5, 0, tzinfo=timezone.utc)
        existing = [
            {
                "id": 10,
                "athlete_id": "alex",
                "local_date": date(2026, 12, 16),
                "discord_message_id": "1001",
                "item_index": 0,
                "words": "eggs",
                "item": "eggs",
                "portion_id": None,
                "amount": 1.0,
                "nutrients": {"protein_g": 18.0, "kcal": 210.0},
                "tolerance": 0.25,
                "status": "estimated",
                "history": [],
            }
        ]
        c = self.FakeCursor([], existing)
        with self.assertRaises(NutritionError) as ctx:
            nutrition.correct_log(
                c,
                "alex",
                {
                    "local_date": "2026-12-16",
                    "discord_message_id": "9999",
                    "words": "x",
                    "items": [{"item": "x", "nutrients": {"protein_g": 10}}],
                },
                now,
            )
        self.assertIn("log_not_found:9999", str(ctx.exception))

        # Unknown portion fails BEFORE deleting existing rows.
        with self.assertRaises(NutritionError) as ctx:
            nutrition.correct_log(
                c,
                "alex",
                {
                    "local_date": "2026-12-16",
                    "discord_message_id": "1001",
                    "words": "eggs",
                    "items": [{"item": "eggs", "portion": "missing", "amount": 1}],
                },
                now,
            )
        self.assertIn("portion_not_found:missing", str(ctx.exception))
        self.assertEqual(len(existing), 1)


URL = os.getenv("TRAINER_TEST_DATABASE_URL") or os.getenv(
    "STATE_STORE_TEST_DATABASE_URL"
)


@unittest.skipUnless(URL, "requires a throwaway Postgres test database URL")
class DatabaseTests(unittest.TestCase):
    """The migration, the library commands and the query on real Postgres."""

    def setUp(self):
        import psycopg2
        from psycopg2.extensions import make_dsn

        from trainer.db import Database

        self.schema = "nutrition_test_" + uuid.uuid4().hex[:12]
        admin = psycopg2.connect(URL)
        admin.autocommit = True
        with admin.cursor() as c:
            c.execute(f"CREATE SCHEMA {self.schema}")
        from trainer import migrate
        from trainer.db import AthleteRepository

        dsn = make_dsn(URL, options=f"-csearch_path={self.schema}")
        self.db = Database(dsn)
        migrate.apply(self.db)
        AthleteRepository(self.db).upsert_athlete("alex", "Alex")
        with self.db.get_cursor() as c:
            c.execute("INSERT INTO bot_state (athlete_id,state) VALUES ('alex','{}')")
            for i in range(7):  # 196 lb Dec 7-13: target 155 for the week of Dec 14
                c.execute(
                    "INSERT INTO daily_metrics (athlete_id, date, weight_kg) VALUES ('alex', %s, %s)",
                    (date(2026, 12, 7) + timedelta(days=i), 196 / 2.2046226218),
                )
        self.admin = admin
        self.addCleanup(self.cleanup)

    def cleanup(self):
        self.db.close()
        with self.admin.cursor() as c:
            c.execute(f"DROP SCHEMA {self.schema} CASCADE")
        self.admin.close()

    def run_cmd(self, fn, *args):
        with self.db.get_cursor() as c:
            return fn(c, "alex", *args)

    def query(self, days=4):
        from trainer.trainer_queries import TrainerQueries

        now = datetime(2026, 12, 17, 20, tzinfo=timezone.utc)  # Dec 17 local
        return TrainerQueries(self.db, "alex").query("nutrition", now=now, days=days)

    def test_library_log_query_and_correction(self):
        now = datetime(2026, 12, 17, 20, tzinfo=timezone.utc)
        self.run_cmd(
            nutrition.add_portion,
            {
                "name": "my shake",
                "aliases": ["protein shake", "the usual shake"],
                "portion": "1 scoop + 12 oz milk",
                "nutrients": {"protein_g": 37, "kcal": 300},
                "source": "label",
            },
        )
        with self.assertRaises(NutritionError):  # an alias can't be claimed twice
            self.run_cmd(
                nutrition.add_portion,
                {
                    "name": "Protein Shake",
                    "portion": "x",
                    "nutrients": {"protein_g": 1},
                    "source": "athlete",
                },
            )
        log = {
            "local_date": "2026-12-16",
            "discord_message_id": "1001",
            "words": "two of the usual shakes and a big burrito",
            "items": [
                {
                    "item": "two of the usual shakes",
                    "portion": "The Usual Shake",
                    "amount": 2,
                },
                {"item": "a big burrito", "nutrients": {"protein_g": 40, "kcal": 900}},
            ],
        }
        first = self.run_cmd(nutrition.log_items, log)
        self.assertEqual(
            [i["status"] for i in first["items"]], ["confirmed", "estimated"]
        )
        again = self.run_cmd(nutrition.log_items, log)  # a retried run
        self.assertEqual(again["status"], "already_logged")

        result = self.query()
        data = result["data"]
        day = {d["date"]: d for d in data["days"]}["2026-12-16"]
        self.assertEqual(day["protein_g"]["best"], 114.0)
        self.assertEqual(day["estimated_items"], 1)
        self.assertEqual(day["target_g"], 155)
        self.assertFalse(day["hit"])
        self.assertEqual(data["protein_target"]["target_g"], 155)
        self.assertIn("food_log", result["provenance"]["tables"])
        self.assertTrue(
            any(r.startswith("food_log:") for r in result["receipt"]["record_refs"])
        )
        self.assertIn("trend_vs_target", data["weight_trend"])

        # A label correction recalculates the past day and keeps the old values.
        fixed = self.run_cmd(
            nutrition.correct_portion,
            {
                "name": "my shake",
                "aliases": ["protein shake", "the usual shake"],
                "portion": "1 scoop + 12 oz milk",
                "nutrients": {"protein_g": 42, "kcal": 320},
                "source": "label",
            },
            now,
        )
        self.assertEqual(fixed["recalculated_log_rows"], 1)
        day = {d["date"]: d for d in self.query()["data"]["days"]}["2026-12-16"]
        self.assertEqual(day["protein_g"]["best"], 124.0)
        with self.db.get_cursor() as c:
            c.execute("SELECT history FROM food_log WHERE item_index=0")
            history = c.fetchone()["history"]
            c.execute("SELECT history FROM food_portion")
            portion_history = c.fetchone()["history"]
        self.assertEqual(history[0]["nutrients"]["protein_g"], 74.0)
        self.assertEqual(portion_history[0]["nutrients"]["protein_g"], 37.0)

        # A log correction replaces the message's rows (even with a different item
        # count), preserves earlier history, and updates nutrition query totals.
        with self.assertRaises(NutritionError):
            self.run_cmd(
                nutrition.correct_log,
                dict(log, discord_message_id="9999"),
                now,
            )
        later = now + timedelta(minutes=5)
        corrected = self.run_cmd(
            nutrition.correct_log,
            {
                "local_date": "2026-12-16",
                "discord_message_id": "1001",
                "words": "two of the usual shakes and a big burrito",
                "items": [
                    {
                        "item": "two of the usual shakes",
                        "portion": "The Usual Shake",
                        "amount": 2,
                    },
                    {
                        "item": "a big burrito",
                        "nutrients": {"protein_g": 105, "kcal": 1100},
                        "tolerance": 0.35,
                    },
                    {
                        "item": "side glass of milk",
                        "nutrients": {"protein_g": 8, "kcal": 90},
                    },
                ],
            },
            later,
        )
        self.assertEqual(corrected["status"], "corrected")
        self.assertEqual(corrected["replaced_rows"], 2)
        day = {d["date"]: d for d in self.query()["data"]["days"]}["2026-12-16"]
        self.assertEqual(day["items"], 3)
        self.assertEqual(day["protein_g"]["best"], 197.0)
        self.assertTrue(day["hit"])
        with self.db.get_cursor() as c:
            c.execute(
                "SELECT item_index, history FROM food_log WHERE discord_message_id='1001' ORDER BY item_index"
            )
            log_rows = c.fetchall()
        self.assertEqual(len(log_rows), 3)
        self.assertEqual(log_rows[0]["history"][0]["nutrients"]["protein_g"], 74.0)
        self.assertEqual(len(log_rows[0]["history"][1]["items"]), 2)
        self.assertEqual(log_rows[1]["history"], [])

    def test_app_food_note_is_listed_until_logged_then_counts(self):
        note = {
            "client_id": "ios-food-note-0001",
            "message_id": "app:ios-food-note-0001",
            "text": "chicken bowl",
            "local_date": "2026-12-16",
            "recorded_at": "2026-12-17T02:00:00+00:00",
            "source": "ios_app",
            "status": "pending_parse",
        }
        old_note = dict(
            note,
            client_id="ios-food-note-0000",
            message_id="app:ios-food-note-0000",
            text="eggs and toast",
            local_date="2026-11-20",
            recorded_at="2026-11-20T16:00:00+00:00",
        )
        reminder = {
            "version": 1,
            "outbox": {},
            "app_entries": {"2026-12-16": [note], "2026-11-20": [old_note]},
        }
        with self.db.get_cursor() as c:
            c.execute(
                "UPDATE bot_state SET state=jsonb_build_object('food_log_reminder_v1', %s::jsonb) WHERE athlete_id='alex'",
                (json.dumps(reminder),),
            )
        data = self.query()["data"]
        self.assertEqual(
            data["unlogged_app_notes"],
            [
                {
                    "message_id": "app:ios-food-note-0000",
                    "local_date": "2026-11-20",
                    "text": "eggs and toast",
                    "received_at": "2026-11-20T16:00:00+00:00",
                },
                {
                    "message_id": "app:ios-food-note-0001",
                    "local_date": "2026-12-16",
                    "text": "chicken bowl",
                    "received_at": "2026-12-17T02:00:00+00:00",
                },
            ],
        )
        self.assertIn("2026-12-16", data["unknown_days"])
        logged = self.run_cmd(
            nutrition.log_items,
            {
                "local_date": "2026-12-16",
                "discord_message_id": "app:ios-food-note-0001",
                "words": "chicken bowl",
                "items": [{"item": "chicken bowl", "nutrients": {"protein_g": 45}}],
            },
        )
        self.assertEqual(logged["status"], "logged")
        data = self.query()["data"]
        self.assertEqual(
            [n["message_id"] for n in data["unlogged_app_notes"]],
            ["app:ios-food-note-0000"],
        )
        self.assertNotIn("2026-12-16", data["unknown_days"])

    def test_query_reads_only_and_an_empty_log_is_unknown(self):
        data = self.query(days=3)["data"]
        self.assertEqual(data["hit_days"], [])
        self.assertEqual(data["short_days"], [])
        self.assertEqual(data["unknown_days"], ["2026-12-15", "2026-12-16"])
        self.assertIsNone(data["seven_day_average"]["protein_g"])
        json.dumps(data)  # serializable


if __name__ == "__main__":
    unittest.main()
