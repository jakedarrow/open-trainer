"""Run intensity check. Fixtures are modeled on the athlete's Nov 19 and Nov 26 run/walks; nothing live."""

import copy
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import unittest

from trainer import run_intensity as ri
from trainer.post_workout_review import STATE_KEY, discover, new_state, prompts, tick
from trainer.trainer_queries import TrainerQueries

UTC = timezone.utc
LIMIT_1000 = {"fastest_seconds_per_mile": 600, "slowest_seconds_per_mile": 1800}
LIMIT_930 = {"fastest_seconds_per_mile": 570, "slowest_seconds_per_mile": 1800}


def watch_run(n, day, jog, reps=5, limit=None, title=None, instructions=None):
    interval = {"work_seconds": jog, "recovery_seconds": 60, "repetitions": reps}
    if limit:
        interval["work_pace_limit"] = limit
    return {
        "id": f"00000000-0000-4000-8000-00000000000{n}",
        "title": title or f"Run/walk {day}",
        "scheduled_at": f"{day}T17:45:00-08:00",
        "timezone": "America/Los_Angeles",
        "warmup_seconds": 300,
        "cooldown_seconds": 300,
        "intervals": [interval],
        "instructions": instructions
        or "Walk 5 min, jogs at full-sentence pace, effort 2-3/10.",
        "condition": "Only if comfortable.",
    }


def approval(approval_id, start, end, runs, approved_at):
    return {
        "status": "approved",
        "approval_id": approval_id,
        "approved_at": approved_at,
        "plan": {"target_start": start, "target_end": end},
        "implementation_state": {
            "watch_running_workouts": {
                "version": 1,
                "approval_id": approval_id,
                "week_start": start,
                "week_end": end,
                "workouts": runs,
            }
        },
    }


# Late-October early-phase week (1-1.5 min jogs), the Nov 18 return week (2 min jogs, no
# structured pace alert), and the Nov 22 rebuild week (alerts at 10:00 then 9:30/mi). The
# rebuild week's document predates the whole-program window: doc ends Nov 28, plan Dec 1.
APPROVALS = {
    "2026-10-26": approval(
        "oct",
        "2026-10-26",
        "2026-11-01",
        [
            watch_run(1, "2026-10-27", 60, instructions="Easy conversational effort."),
            watch_run(
                2, "2026-10-29", 60, reps=6, instructions="Easy conversational effort."
            ),
            watch_run(
                3, "2026-10-31", 90, reps=6, instructions="Easy conversational effort."
            ),
        ],
        "2026-10-26T02:55:00+00:00",
    ),
    "2026-11-18": approval(
        "nov18",
        "2026-11-18",
        "2026-11-24",
        [
            watch_run(1, "2026-11-19", 120),
            watch_run(2, "2026-11-22", 120),
            watch_run(3, "2026-11-24", 120),
        ],
        "2026-11-18T06:00:00+00:00",
    ),
    "2026-11-22": approval(
        "nov22",
        "2026-11-22",
        "2026-11-28",
        [
            watch_run(1, "2026-11-22", 120, limit=LIMIT_1000),
            watch_run(2, "2026-11-24", 180, limit=LIMIT_1000),
            watch_run(3, "2026-11-26", 240, limit=LIMIT_930),
        ],
        "2026-11-27T19:00:00+00:00",
    ),
}
APPROVALS["2026-11-22"]["plan"]["target_end"] = "2026-12-01"


def run(external, start, minutes, meters, hr):
    return {
        "source": "apple_health",
        "external_id": external,
        "workout_type": "Running",
        "start_time": start,
        "end_time": start + timedelta(minutes=minutes),
        "duration_min": Decimal(str(minutes)),
        "distance_meters": None if meters is None else Decimal(str(meters)),
        "avg_heart_rate_bpm": None if hr is None else Decimal(str(hr)),
        "notes": None,
    }


HISTORY = [
    run("oct27", datetime(2026, 10, 28, 0, 46, tzinfo=UTC), 20.17, 2880.7, 140.0),
    run("oct29", datetime(2026, 10, 29, 14, 1, tzinfo=UTC), 23.36, 3073.9, 117.0),
    run("oct31", datetime(2026, 10, 31, 14, 22, tzinfo=UTC), 47.34, 6775.3, 127.6),
    # Thu Nov 19: about 9:28/mi average including walk breaks, cut short.
    run("nov19", datetime(2026, 11, 20, 2, 2, tzinfo=UTC), 15.45, 2623.2, 139.0),
    # Sat Nov 21: no run prescribed that day.
    run("nov21", datetime(2026, 11, 21, 22, 31, tzinfo=UTC), 25.11, 3444.0, 123.2),
    run("nov22", datetime(2026, 11, 22, 20, 52, tzinfo=UTC), 25.15, 2896.8, 105.9),
    # Tue Nov 24: the easy reference, 141.5 bpm.
    run("nov24", datetime(2026, 11, 25, 3, 2, tzinfo=UTC), 30.09, 4602.7, 141.5),
    # Thu Nov 26: 153 bpm at a similar pace, legs sore from first back squats.
    run("nov26", datetime(2026, 11, 26, 22, 30, tzinfo=UTC), 35.21, 5455.7, 153.2),
]
NOW = datetime(2026, 11, 27, 20, tzinfo=UTC)


def verdicts(rows=HISTORY, since=datetime(2026, 11, 17, 8, tzinfo=UTC)):
    return {
        v["evidence_ref"].split(":")[-1]: v
        for v in ri.evaluate(copy.deepcopy(rows), APPROVALS, {}, since)
    }


class VerdictTests(unittest.TestCase):
    def test_nov19_fast_run_walk_is_flagged_on_hr_and_reports_walks_in_average(self):
        v = verdicts()["nov19"]
        self.assertEqual(v["verdict"], "harder_than_prescribed")
        self.assertEqual(v["hr_check"]["delta_bpm"], 11.4)
        self.assertEqual(v["hr_check"]["baseline"]["basis"], "recent_easy_runs")
        self.assertEqual(v["prescribed"]["approval_id"], "nov18")
        self.assertEqual(v["actual"]["avg_pace_per_mile"], "9:29")
        self.assertTrue(v["pace_check"]["avg_pace_includes_walks"])
        self.assertEqual(v["pace_check"]["status"], "no_pace_limit_prescribed")
        self.assertEqual(v["duration_check"]["status"], "shorter")
        self.assertIn("avg HR +11 bpm over your easy baseline", v["summary"])

    def test_nov26_elevated_hr_against_pace_matched_easy_runs(self):
        v = verdicts()["nov26"]
        self.assertEqual(v["verdict"], "harder_than_prescribed")
        self.assertEqual(
            v["prescribed"]["approval_id"], "nov22"
        )  # revised week supersedes the older one
        self.assertEqual(v["prescribed"]["pace_limit_seconds_per_mile"], 570)
        self.assertEqual(v["hr_check"]["baseline"]["basis"], "pace_matched_easy_runs")
        self.assertEqual(v["hr_check"]["baseline"]["median_bpm"], 139.0)
        self.assertIn(
            "workout:apple_health:nov24", v["hr_check"]["baseline"]["evidence_refs"]
        )
        self.assertEqual(v["hr_check"]["delta_bpm"], 14.2)
        # The jog estimate is only a note; it never decides the verdict alone.
        self.assertEqual(v["pace_check"]["status"], "possibly_exceeded")
        self.assertEqual(v["pace_check"]["estimated_jog_pace_per_mile"], "8:22")
        self.assertEqual(
            ri.heads_up(v),
            "Heads-up: avg HR was 14 bpm above your recent easy runs. Did it feel harder than easy?",
        )

    def test_nov24_reference_run_is_easy_and_estimate_stays_a_note(self):
        v = verdicts()["nov24"]
        self.assertEqual(v["verdict"], "easy_as_prescribed")
        self.assertEqual(v["hr_check"]["status"], "normal")
        self.assertIn("possibly faster", v["summary"])
        self.assertIsNone(ri.heads_up(v))

    def test_effort_scores_are_shown_and_missing_ones_stay_blank(self):
        """`runs` shows Apple's estimate and the athlete's Watch rating; no score is None."""
        rows = copy.deepcopy(HISTORY)
        rows[-1]["effort_score_estimated"] = Decimal("6.0")
        rows[-1]["effort_score_user"] = Decimal("7.0")
        v = verdicts(rows)
        self.assertEqual(
            v["nov26"]["actual"]["effort_score"],
            {"apple_estimate": 6.0, "watch_rating": 7.0},
        )
        self.assertEqual(
            v["nov24"]["actual"]["effort_score"],
            {"apple_estimate": None, "watch_rating": None},
        )

    def test_missing_match_is_unknown(self):
        v = verdicts()["nov21"]
        self.assertEqual(v["verdict"], "unknown")
        self.assertEqual(v["summary"], "unknown: no prescribed run that day")
        self.assertNotIn("prescribed", v)

    def test_missing_hr_is_unknown_not_easy(self):
        rows = copy.deepcopy(HISTORY)
        rows[-1]["avg_heart_rate_bpm"] = None
        v = verdicts(rows)["nov26"]
        self.assertEqual(v["verdict"], "unknown")
        self.assertTrue(v["summary"].startswith("unknown: missing HR"))
        self.assertEqual(v["hr_check"], {"status": "missing_hr"})

    def test_missing_hr_still_flags_average_pace_faster_than_limit(self):
        rows = copy.deepcopy(HISTORY)
        rows[-1].update(
            avg_heart_rate_bpm=None, distance_meters=Decimal("6200")
        )  # 9:08/mi with walks
        v = verdicts(rows)["nov26"]
        self.assertEqual(v["verdict"], "harder_than_prescribed")
        self.assertEqual(v["pace_check"]["status"], "exceeded")
        self.assertIn("faster than the 9:30/mi jog alert", ri.heads_up(v))

    def test_missing_distance_and_short_history(self):
        rows = [
            run("only", datetime(2026, 11, 26, 22, 30, tzinfo=UTC), 35.0, None, 150.0)
        ]
        v = verdicts(rows)["only"]
        self.assertEqual(v["pace_check"]["status"], "unknown_missing_distance")
        self.assertEqual(v["hr_check"]["status"], "no_baseline")
        self.assertEqual(v["verdict"], "unknown")

    def test_much_longer_session_is_harder(self):
        v = verdicts(since=datetime(2026, 10, 30, tzinfo=UTC))["oct31"]
        self.assertEqual(v["duration_check"]["status"], "longer")
        self.assertEqual(v["verdict"], "harder_than_prescribed")

    def test_review_snapshot_wins_over_later_revision(self):
        snapshot = {
            "s": {
                "aliases": ["apple_health:nov26"],
                "approval_id": "snap",
                "planned_run": watch_run(9, "2026-11-26", 180, limit=LIMIT_1000),
            }
        }
        v = {
            x["evidence_ref"]: x
            for x in ri.evaluate(copy.deepcopy(HISTORY), APPROVALS, snapshot)
        }["workout:apple_health:nov26"]
        self.assertEqual(v["prescribed"]["approval_id"], "snap")
        self.assertEqual(
            v["prescribed"]["match_source"], "post_workout_review_snapshot"
        )

    def test_instruction_pace_is_fallback_only(self):
        r = watch_run(
            1,
            "2026-11-26",
            240,
            instructions="The Watch buzzes if you go faster than 9:45/mi.",
        )
        self.assertEqual(ri.prescription_summary(r)["pace_limit_seconds_per_mile"], 585)
        self.assertEqual(
            ri.prescription_summary(r)["pace_limit_source"], "instructions_text"
        )

    def test_enabled_only_for_explicit_true(self):
        self.assertFalse(ri.enabled({}))
        self.assertFalse(ri.enabled({ri.SETTING_ENV: "1"}))
        self.assertTrue(ri.enabled({ri.SETTING_ENV: "TRUE"}))


class Cursor:
    def __init__(self, responses):
        self.responses = iter(responses)
        self.calls = []

    def execute(self, sql, params=None):
        self.calls.append((sql, params))
        self.result = next(self.responses)

    def fetchone(self):
        return self.result

    def fetchall(self):
        return self.result

    def __enter__(self):
        return self

    def __exit__(self, *a):
        pass


class FakeDB:
    def __init__(self, responses):
        self.c = Cursor(responses)

    @contextmanager
    def get_connection(self):
        yield self

    @contextmanager
    def get_cursor(self):
        yield self.c

    def cursor(self, **kw):
        return self.c


class QueryTests(unittest.TestCase):
    def test_runs_query_is_readonly_with_receipts_and_coverage(self):
        db = FakeDB(
            [
                None,
                {"home_tz": "America/Los_Angeles"},
                copy.deepcopy(HISTORY),
                {"approvals": APPROVALS, "sessions": {}},
                [],
            ]
        )
        r = TrainerQueries(db, "alex").query("runs", now=NOW, days=10)
        self.assertTrue(
            all(
                sql.lstrip().startswith(("SELECT", "SET TRANSACTION"))
                for sql, _ in db.c.calls
            )
        )
        self.assertIn("REPEATABLE READ READ ONLY", db.c.calls[0][0])
        cov = r["data"]["coverage"]
        self.assertEqual(cov["runs"], 5)
        self.assertEqual(cov["matched_to_prescription"], 4)
        self.assertEqual(
            cov["verdicts"],
            {"harder_than_prescribed": 2, "easy_as_prescribed": 2, "unknown": 1},
        )
        self.assertEqual(
            r["data"]["runs"][0]["evidence_ref"], "workout:apple_health:nov26"
        )
        refs = r["receipt"]["record_refs"]
        self.assertIn(
            "workout:apple_health:oct31", refs
        )  # baseline evidence outside the window
        self.assertIn("approval:nov22", refs)
        self.assertEqual(r["window"]["baseline_lookback_days"], 28)
        self.assertTrue(r["data"]["limitations"])


class Store:
    """Review store with a fake read-only DB for the hook's queries."""

    def __init__(self, root, rows):
        self.root = root
        self.rows = rows
        self.saves = []
        self.athlete = "alex"
        self.db = FakeDB(
            [copy.deepcopy(HISTORY), {"approvals": APPROVALS, "sessions": {}}]
        )

    def load(self):
        return copy.deepcopy(self.root)

    def save(self, state):
        self.root[STATE_KEY] = copy.deepcopy(state)
        self.saves.append(copy.deepcopy(state))

    def workouts(self, now):
        return self.rows

    def active_concerns(self):
        return []


class API:
    channel = "channel"
    user = "alex"
    bot_id = "bot"

    def __init__(self):
        self.sent = []

    def check(self):
        pass

    def messages(self, after):
        return []

    def send(self, event):
        self.sent.append(copy.deepcopy(event))
        return {"id": str(100 + len(self.sent)), "timestamp": NOW.isoformat()}


class HookTests(unittest.TestCase):
    def build(self):
        nov26 = copy.deepcopy(HISTORY[-1])
        state = new_state(datetime(2026, 11, 26, tzinfo=UTC), "alex", "channel", "1")
        a = copy.deepcopy(APPROVALS["2026-11-22"])
        a["plan"]["target_end"] = (
            "2026-11-28"  # current approvals pass strict delivery validation
        )
        return state, a, nov26

    def test_disabled_by_default_leaves_check_in_unchanged(self):
        state, a, row = self.build()
        discover(state, [row], a, NOW)
        prompts(state, [row], a, NOW)
        before = copy.deepcopy(state)
        self.assertEqual(ri.annotate_post_prompts(state, object(), NOW, environ={}), 0)
        self.assertEqual(state, before)

    def test_enabled_appends_one_sentence_to_the_existing_post_message(self):
        state, a, row = self.build()
        discover(state, [row], a, NOW)
        prompts(state, [row], a, NOW)
        store = Store({}, [row])
        self.assertEqual(
            ri.annotate_post_prompts(
                state, store, NOW, environ={ri.SETTING_ENV: "true"}
            ),
            1,
        )
        sid = next(iter(state["sessions"]))
        event = state["outbox"]["post:" + sid]
        first, question = event["content"].split("\n\n", 1)
        self.assertTrue(
            first.endswith(
                "Heads-up: avg HR was 14 bpm above your recent easy runs. Did it feel harder than easy?"
            )
        )
        self.assertTrue(question.startswith("How hard did it feel"))
        self.assertEqual(len(state["outbox"]), 1)  # no standalone message
        self.assertEqual(
            state["sessions"][sid]["intensity_check"]["verdict"],
            "harder_than_prescribed",
        )
        self.assertTrue(
            all(sql.lstrip().startswith("SELECT") for sql, _ in store.db.c.calls)
        )
        # Checked once: a second pass does not query or append again.
        content = event["content"]
        self.assertEqual(
            ri.annotate_post_prompts(
                state, store, NOW, environ={ri.SETTING_ENV: "true"}
            ),
            0,
        )
        self.assertEqual(event["content"], content)

    def test_database_error_never_blocks_the_check_in(self):
        state, a, row = self.build()
        discover(state, [row], a, NOW)
        prompts(state, [row], a, NOW)
        store = Store({}, [row])
        store.db = FakeDB([])  # first execute raises StopIteration
        before = copy.deepcopy(state)
        self.assertEqual(
            ri.annotate_post_prompts(
                state, store, NOW, environ={ri.SETTING_ENV: "true"}
            ),
            0,
        )
        self.assertEqual(state, before)

    def test_sent_messages_are_never_edited(self):
        state, a, row = self.build()
        discover(state, [row], a, NOW)
        prompts(state, [row], a, NOW)
        for e in state["outbox"].values():
            e["status"] = "sent"
        before = copy.deepcopy(state)
        self.assertEqual(
            ri.annotate_post_prompts(
                state, object(), NOW, environ={ri.SETTING_ENV: "true"}
            ),
            0,
        )
        self.assertEqual(state, before)

    def test_tick_delivers_heads_up_when_enabled(self):
        import os
        from unittest.mock import patch

        state, a, row = self.build()
        root = {
            STATE_KEY: state,
            "current_approved_coaching_week": "2026-11-22",
            "approved_coaching_weeks": {"2026-11-22": a},
        }
        store = Store(root, [row])
        api = API()
        with patch.dict(os.environ, {ri.SETTING_ENV: "true"}):
            tick(store, api, now=NOW)
        self.assertEqual(len(api.sent), 1)
        self.assertIn("Heads-up: avg HR was 14 bpm", api.sent[0]["content"])

    def test_tick_unchanged_when_disabled(self):
        import os
        from unittest.mock import patch

        state, a, row = self.build()
        root = {
            STATE_KEY: state,
            "current_approved_coaching_week": "2026-11-22",
            "approved_coaching_weeks": {"2026-11-22": a},
        }
        store = Store(root, [row])
        api = API()
        with patch.dict(os.environ, {ri.SETTING_ENV: "false"}):
            tick(store, api, now=NOW)
        self.assertEqual(len(api.sent), 1)
        self.assertNotIn("Heads-up", api.sent[0]["content"])
        self.assertEqual(store.db.c.calls, [])


if __name__ == "__main__":
    unittest.main()
