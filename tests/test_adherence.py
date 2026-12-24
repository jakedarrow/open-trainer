"""Plan-vs-actual comparison, modeled on the athlete's Nov 18-27 2026 sessions."""

import copy
from datetime import date, datetime, timedelta, timezone
import unittest

from trainer import adherence
from trainer import exercise_library
from trainer.adherence import compare_days, progression, programs_from_state
from tests.test_trainer_queries import FakeDB
from trainer.trainer_metrics import group_workouts
from trainer.trainer_queries import TrainerQueries

UTC = timezone.utc
LA = "America/Los_Angeles"
NOW = datetime(2026, 11, 27, 21, 0, tzinfo=UTC)  # Fri Nov 27, 1pm in Los Angeles
LIB = exercise_library.load()
LB = 1 / adherence.KG_TO_LB


def kg(pounds):
    return round(pounds * LB, 2)


def day(date_, kind, sid, start=None, minutes=None, title=None, **extra):
    if start:
        begin = datetime.fromisoformat(f"{date_}T{start}:00-08:00")
        event = {
            "start": {"dateTime": begin.isoformat(), "timeZone": LA},
            "end": {
                "dateTime": (begin + timedelta(minutes=minutes)).isoformat(),
                "timeZone": LA,
            },
        }
    else:
        event = {
            "start": {"date": date_},
            "end": {"date": str(date.fromisoformat(date_) + timedelta(days=1))},
        }
    event.update(
        summary=title or f"PT - {kind} {date_}",
        description="<p>Bench press 3x8-12 @~130 lb. Prose is never parsed.</p>",
    )
    return {
        "date": date_,
        "kind": kind,
        "zone": LA,
        "session_id": sid,
        "event": event,
        **extra,
    }


def routine_set(pounds=None, low=None, high=None, reps=None, kind="normal"):
    return {
        "type": kind,
        "weight_kg": kg(pounds) if pounds else None,
        "reps": reps,
        "rep_range": {"start": low, "end": high} if low else None,
    }


NOV25_ROUTINE = {
    "title": "Wed Nov 25 • Legs A + Chest",
    "exercises": [
        {"title": "Step Down (Low Box)", "sets": [routine_set(reps=8)] * 2},
        {
            "title": "Standing Calf Raise (Machine)",
            "sets": [routine_set(180, reps=12)] * 2,
        },
        {"title": "Tibialus Raise", "sets": [routine_set(reps=20)] * 2},
        {"title": "Pendulum Squat (Machine)", "sets": [routine_set(90, 8, 10)] * 3},
        {"title": "Lateral Raise (Cable)", "sets": [routine_set(12.5, 12, 20)] * 3},
        {
            "title": "Bench Press (Barbell)",
            "sets": [routine_set(45, reps=10, kind="warmup")]
            + [routine_set(130, 8, 12)] * 3,
        },
        {"title": "Lat Pulldown (Cable)", "sets": [routine_set(100, 10, 12)] * 3},
        {"title": "Leg Extension (Machine)", "sets": [routine_set(None, 10, 12)] * 2},
        {"title": "Seated Chest Flys (Cable)", "sets": [routine_set(45, 10, 12)] * 2},
        {
            "title": "Back Extension (Hyperextension)",
            "sets": [routine_set(reps=15)] * 2,
        },
        {"title": "Face Pull", "sets": [routine_set(30, 12, 15)] * 2},
    ],
}


def approval(
    aid, program, approved_at, start, end, days, routines=None, specs=None, watch=None
):
    state = {
        "hevy_routines": {
            "routines": routines or {},
            **({"routine_specs": specs} if specs else {}),
        }
    }
    if watch:
        state["watch_running_workouts"] = {"workouts": watch}
    return {
        "approval_id": aid,
        "program_id": program,
        "status": "approved",
        "approved_at": approved_at,
        "revision": 1,
        "plan": {"target_start": start, "target_end": end, "days": days},
        "implementation_state": state,
    }


def watch_run(scheduled, reps, work, recovery=60):
    return {
        "id": "watch-" + scheduled[:10],
        "scheduled_at": scheduled,
        "warmup_seconds": 300,
        "cooldown_seconds": 300,
        "intervals": [
            {"repetitions": reps, "work_seconds": work, "recovery_seconds": recovery}
        ],
    }


def state(nov25_specs=True):
    nov18 = approval(
        "return-18",
        "alex-return",
        "2026-11-18T06:01:30+00:00",
        "2026-11-18",
        "2026-11-24",
        [
            day("2026-11-18", "lift", "nov18-upper-a", "17:30", 60),
            day("2026-11-19", "run", "nov19-run", "17:45", 25),
            day("2026-11-20", "recovery", "nov20-recovery"),
        ],
        watch=[watch_run("2026-11-19T17:45:00-08:00", 5, 120)],
    )
    rebuild_days = [
        day("2026-11-23", "recovery", "nov23-recovery"),
        day("2026-11-24", "run", "nov24-run", "17:45", 30),
        day(
            "2026-11-25",
            "lift",
            "nov25-lift-a",
            "18:30",
            50,
            "PT - Legs A + Chest – Wed, Nov 25",
        ),
        day("2026-11-26", "run", "nov26-run", "09:00", 35),
        day("2026-11-27", "recovery", "nov27-recovery"),
    ]
    specs = (
        {"nov25-lift-a": {"captured_at": "2026-11-22T00:00:00Z", **NOV25_ROUTINE}}
        if nov25_specs
        else None
    )
    rev1 = approval(
        "rebuild-rev1",
        "alex-block",
        "2026-11-21T23:59:47+00:00",
        "2026-11-22",
        "2026-12-01",
        rebuild_days,
        {"nov25-lift-a": "routine-25"},
        specs,
    )
    # A revision approved on Nov 27 must not rewrite what was in force on Nov 25.
    late = copy.deepcopy(rev1)
    late.update(approval_id="rebuild-rev4", approved_at="2026-11-27T19:03:05+00:00")
    late["plan"]["days"][2]["session_id"] = "nov25-renamed"
    nov27 = approval(
        "rebuild2",
        "alex-block-2",
        "2026-11-27T20:17:05+00:00",
        "2026-11-27",
        "2026-12-07",
        [
            day("2026-11-27", "recovery", "nov27-recovery"),
            day("2026-11-28", "run", "nov28-long-run", "10:00", 35),
        ],
    )
    legacy = {
        "approval_id": "old-format",
        "status": "approved",
        "approved_at": "2026-10-26T02:55:24+00:00",
        "plan": {"days": [{"day": "Monday", "session": "Push"}]},
    }
    return {
        "approved_coaching_weeks": {
            "2026-10-26": legacy,
            "2026-11-18": nov18,
            "2026-11-22": late,
            "2026-11-27": nov27,
        },
        "approved_program_history_v1": {"rebuild-rev1": rev1},
    }


def workout(source, identity, kind, start, minutes, title=None):
    begin = datetime.fromisoformat(start)
    return {
        "source": source,
        "external_id": identity,
        "workout_type": kind,
        "start_time": begin,
        "end_time": begin + timedelta(minutes=minutes),
        "duration_min": minutes,
        "distance_meters": None,
        "avg_heart_rate_bpm": None,
        "avg_power_watts": None,
        "avg_cadence_spm": None,
        "notes": title,
    }


def lift_sets(workout_id, start, exercises):
    rows = []
    for title, sets in exercises:
        for i, (pounds, reps, *kind) in enumerate(sets):
            rows.append(
                {
                    "source": "hevy",
                    "external_id": f"{workout_id}:{title}:{i}",
                    "workout_external_id": workout_id,
                    "exercise_title": title,
                    "weight_kg": kg(pounds) if pounds is not None else None,
                    "reps": reps,
                    "rpe": None,
                    "set_type": kind[0] if kind else "normal",
                    "set_order": i + 1,
                    "performed_at": start,
                }
            )
    return rows


NOV19_LIFT = [
    (
        "Incline Bench Press (Barbell)",
        [(45, 20, "warmup"), (115, 15), (115, 12), (115, 10)],
    ),
    ("Seated Chest Flys (Cable)", [(35, 15), (45, 15)]),
]
NOV25_LIFT = [
    ("Step Down (Low Box)", [(0, 15), (0, 15)]),
    ("Tibialus Raise", [(0, 15), (0, 20)]),
    ("Squat (Barbell)", [(45, 15, "warmup"), (95, 15), (115, 15), (115, 15)]),
    ("Lateral Raise (Cable)", [(12.5, 15)] * 3),
    ("Bench Press (Barbell)", [(120, 16)] * 3),
    ("Cable Crunch", [(70, 15), (90, 12), (80, 10)]),
    ("Lat Pulldown (Cable)", [(110, 15), (120, 15), (110, 10)]),
]


def rows_and_sets():
    rows = [
        workout(
            "hevy",
            "lift18",
            "strength",
            "2026-11-18T21:13:44-08:00",
            29.6,
            "Wed Nov 18 • Support + Upper A",
        ),
        workout("apple_health", "run19", "Running", "2026-11-19T18:02:45-08:00", 15.4),
        workout(
            "hevy",
            "lift19",
            "strength",
            "2026-11-19T18:37:26-08:00",
            52.2,
            "Evening workout",
        ),
        workout(
            "apple_health",
            "hk19",
            "Traditional Strength Training",
            "2026-11-19T18:37:30-08:00",
            52.0,
        ),
        workout("apple_health", "run24", "Running", "2026-11-24T19:02:21-08:00", 30.1),
        workout(
            "hevy",
            "lift25",
            "strength",
            "2026-11-25T15:50:22-08:00",
            107.6,
            "Wed Nov 25 • Legs A + Chest",
        ),
        workout("apple_health", "run26", "Running", "2026-11-26T14:30:59-08:00", 35.2),
        workout(
            "apple_health",
            "hk27",
            "Strength Training",
            "2026-11-27T09:00:52-08:00",
            31.4,
        ),
        workout("apple_health", "bike27", "Cycling", "2026-11-27T09:50:45-08:00", 13.0),
    ]
    sets = lift_sets(
        "lift18",
        "2026-11-18T21:13:44-08:00",
        [("Bench Press (Barbell)", [(115, 15)] * 3)],
    )
    sets += lift_sets("lift19", "2026-11-19T18:37:26-08:00", NOV19_LIFT)
    sets += lift_sets("lift25", "2026-11-25T15:50:22-08:00", NOV25_LIFT)
    return rows, sets


def sessions():
    rows, sets = rows_and_sets()
    return group_workouts(rows, sets)


def compare(
    st=None,
    routines=None,
    first=date(2026, 11, 18),
    today=date(2026, 11, 27),
    now=NOW,
    items=None,
):
    st = st or state()
    programs, _ = programs_from_state(
        st["approved_coaching_weeks"], st["approved_program_history_v1"]
    )
    return {
        d["date"]: d
        for d in compare_days(
            programs,
            sessions() if items is None else items,
            first,
            today,
            now,
            LA,
            routines,
            LIB,
        )
    }


class AdherenceTests(unittest.TestCase):
    def test_nov19_run_matches_and_extra_lift_is_unplanned(self):
        d = compare()["2026-11-19"]
        statuses = [
            (s["status"], (s.get("planned") or s.get("actual"))["kind"])
            for s in d["sessions"]
        ]
        self.assertEqual(statuses, [("matched", "run"), ("unplanned", "lift")])
        run = d["sessions"][0]
        # The planned length comes from the typed Watch run: 5 + 5x(2+1) + 5 = 25 min.
        self.assertEqual(run["planned"]["planned_duration_source"], "watch_workout")
        self.assertEqual(
            run["duration"],
            {"planned_min": 25.0, "actual_min": 15.4, "delta_min": -9.6, "ratio": 0.62},
        )
        lift = d["sessions"][1]
        self.assertEqual(lift["actual"]["sources"], ["hevy", "apple_health"])
        self.assertEqual(
            [e["exercise_title"] for e in lift["lift"]["actual_exercises"]],
            ["Incline Bench Press (Barbell)", "Seated Chest Flys (Cable)"],
        )
        self.assertEqual(
            lift["lift"]["actual_exercises"][0]["set_count"], 3
        )  # warmup excluded

    def test_nov25_substitution_additions_omissions_loads_and_duration(self):
        s = compare()["2026-11-25"]["sessions"][0]
        self.assertEqual(s["status"], "matched")
        lift = s["lift"]
        self.assertEqual(lift["prescription"]["source"], "stored_routine_spec")
        self.assertEqual(lift["exercise_comparison"], "compared")
        summary = lift["summary"]
        self.assertEqual(
            summary["substitutions"],
            [{"prescribed": "Pendulum Squat (Machine)", "actual": "Squat (Barbell)"}],
        )
        self.assertEqual(summary["added"], ["Cable Crunch"])
        self.assertEqual(
            summary["omitted"],
            [
                "Standing Calf Raise (Machine)",
                "Leg Extension (Machine)",
                "Seated Chest Flys (Cable)",
                "Back Extension (Hyperextension)",
                "Face Pull",
            ],
        )
        bench = next(
            r
            for r in lift["exercises"]
            if r.get("prescribed", {}).get("exercise_title") == "Bench Press (Barbell)"
        )
        self.assertEqual(
            bench["prescribed"]["set_count"], 3
        )  # warmup not prescribed working volume
        self.assertEqual(
            (bench["prescribed"]["reps_min"], bench["prescribed"]["reps_max"]), (8, 12)
        )
        self.assertEqual(bench["prescribed"]["weight_lb"], 130.0)
        self.assertEqual(bench["top_load_delta_lb"], -10.0)
        self.assertEqual(
            bench["reps_vs_target_sets"],
            {"above": 3, "within": 0, "below": 0, "unknown": 0},
        )
        squat = next(r for r in lift["exercises"] if r["status"] == "substituted")
        self.assertEqual(squat["movement_pattern"], "bilateral_knee_dominant")
        self.assertEqual(squat["actual"]["set_count"], 3)
        self.assertEqual(s["duration"]["planned_min"], 50.0)
        self.assertEqual(s["duration"]["ratio"], 2.15)
        flags = adherence.adherence_summary([compare()["2026-11-25"]])["flags"]
        self.assertIn("duration_far_from_plan", [f["flag"] for f in flags])

    def test_nov27_healthkit_only_lift_is_unplanned_with_unknown_detail(self):
        d = compare()["2026-11-27"]
        self.assertEqual(d["approval_id"], "rebuild2")
        self.assertEqual(d["planned_non_training"][0]["kind"], "recovery")
        (s,) = d["sessions"]
        self.assertEqual(s["status"], "unplanned")
        self.assertEqual(s["lift"]["exercise_comparison"], "unknown")
        self.assertEqual([a["workout_type"] for a in d["other_activity"]], ["Cycling"])

    def test_missing_record_is_unknown_not_skipped_and_today_is_pending(self):
        items = [s for s in sessions() if "run26" not in s["evidence_ref"]]
        d = compare(items=items)["2026-11-26"]["sessions"][0]
        self.assertEqual(d["status"], "unknown")
        self.assertEqual(
            d["reason"], "scheduled; no synced workout (not evidence it was skipped)"
        )
        later = compare(
            first=date(2026, 11, 28),
            today=date(2026, 11, 28),
            now=datetime(2026, 11, 28, 17, tzinfo=UTC),
        )
        self.assertEqual(later["2026-11-28"]["sessions"][0]["status"], "pending")

    def test_revision_approved_after_the_day_does_not_replace_what_was_in_force(self):
        d = compare()["2026-11-25"]
        self.assertEqual(d["approval_id"], "rebuild-rev1")
        self.assertEqual(d["sessions"][0]["planned"]["session_id"], "nov25-lift-a")
        self.assertEqual(d["other_approvals_covering_date"], 1)

    def test_without_structured_spec_prescription_is_unknown_and_prose_is_ignored(self):
        lift = compare(state(nov25_specs=False))["2026-11-25"]["sessions"][0]["lift"]
        self.assertEqual(lift["prescription"]["status"], "unknown")
        self.assertIn("--external", lift["prescription"]["reason"])
        self.assertEqual(lift["exercise_comparison"], "unknown")
        self.assertNotIn("130", str(lift))
        unlinked = compare()["2026-11-18"]["sessions"][0]["lift"]["prescription"]
        self.assertIn("No Hevy routine is linked", unlinked["reason"])

    def test_hevy_readback_edited_after_session_compares_exercises_but_not_loads(self):
        edited = {
            "routine-25": {
                "status": "ok",
                "routine": {**NOV25_ROUTINE, "updated_at": "2026-11-26T01:38:05.149Z"},
            }
        }
        lift = compare(state(nov25_specs=False), edited)["2026-11-25"]["sessions"][0][
            "lift"
        ]
        self.assertEqual(lift["prescription"]["status"], "modified_after_session")
        self.assertEqual(lift["exercise_comparison"], "compared_exercise_list_only")
        self.assertEqual(
            lift["summary"]["substitutions"][0]["actual"], "Squat (Barbell)"
        )
        bench = next(
            r
            for r in lift["exercises"]
            if r.get("prescribed", {}).get("exercise_title") == "Bench Press (Barbell)"
        )
        self.assertEqual(bench["dose_comparison"], "unknown")
        self.assertNotIn("weight_kg", bench["prescribed"])
        fresh = {
            "routine-25": {
                "status": "ok",
                "routine": {**NOV25_ROUTINE, "updated_at": "2026-11-22T00:00:59Z"},
            }
        }
        lift = compare(state(nov25_specs=False), fresh)["2026-11-25"]["sessions"][0][
            "lift"
        ]
        self.assertEqual(lift["prescription"]["status"], "available")
        failed = compare(
            state(nov25_specs=False), {"routine-25": {"status": "fetch_failed"}}
        )
        self.assertEqual(
            failed["2026-11-25"]["sessions"][0]["lift"]["prescription"]["status"],
            "unknown",
        )

    def test_undated_approval_formats_are_reported_not_guessed(self):
        _, undated = programs_from_state(state()["approved_coaching_weeks"], {})
        self.assertEqual(undated, ["old-format"])

    def test_needed_routine_ids_skip_stored_specs(self):
        st = state(nov25_specs=False)
        programs, _ = programs_from_state(
            st["approved_coaching_weeks"], st["approved_program_history_v1"]
        )
        self.assertEqual(
            adherence.needed_routine_ids(
                programs, date(2026, 11, 18), date(2026, 11, 27)
            ),
            ["routine-25"],
        )
        st = state()
        programs, _ = programs_from_state(
            st["approved_coaching_weeks"], st["approved_program_history_v1"]
        )
        self.assertEqual(
            adherence.needed_routine_ids(
                programs, date(2026, 11, 18), date(2026, 11, 27)
            ),
            [],
        )


def lift_day(date_, sid, name, label):
    return day(date_, "lift", sid, "17:30", 60, f"PT - {name} – {label}")


def spec(*titles, title=None):
    return {
        "captured_at": "2030-01-01T00:00:00Z",
        "exercises": [{"title": t, "sets": [routine_set(100, 6, 8)]} for t in titles],
        **({"title": title} if title else {}),
    }


class MovedLiftTests(unittest.TestCase):
    """Invented week: Tue Jan 8 Legs, Thu Jan 10 Upper, program Jan 6 to 12 2030."""

    LEGS = lift_day("2030-01-08", "tue", "Legs", "Tue, Jan 8")
    UPPER = lift_day("2030-01-10", "thu", "Upper", "Thu, Jan 10")

    def plan(self, days, aid="rev1", approved="2030-01-05T20:00:00+00:00", specs=None):
        specs = specs or {
            "tue": spec("Squat (Barbell)"),
            "thu": spec("Bench Press (Barbell)"),
        }
        return approval(
            aid, "block", approved, "2030-01-06", "2030-01-12", days, {}, specs
        )

    def run_days(self, plans, lifts, today="2030-01-13", first="2030-01-06"):
        rows, sets = [], []
        for i, (start, title, exercise) in enumerate(lifts):
            rows.append(workout("hevy", f"w{i}", "strength", start, 60, title))
            sets += lift_sets(f"w{i}", start, [(exercise, [(100, 8)])])
        end = date.fromisoformat(today)
        return compare(
            {
                "approved_coaching_weeks": {p["approval_id"]: p for p in plans},
                "approved_program_history_v1": {},
            },
            first=date.fromisoformat(first),
            today=end,
            now=datetime(end.year, end.month, end.day, 20, tzinfo=UTC),
            items=group_workouts(rows, sets),
        )

    def counts(self, days):
        return adherence.adherence_summary(list(days.values()))["by_kind"]["lift"]

    def test_swapped_days_match_the_routines_done(self):
        days = self.run_days(
            [self.plan([self.LEGS, self.UPPER])],
            [
                (
                    "2030-01-08T17:30:00-08:00",
                    "Thu Jan 10 • Upper",
                    "Bench Press (Barbell)",
                ),
                ("2030-01-10T17:30:00-08:00", "Tue Jan 8 • Legs", "Squat (Barbell)"),
            ],
        )
        self.assertEqual(
            self.counts(days),
            {"matched": 2, "unknown": 0, "pending": 0, "unplanned": 0},
        )
        (tuesday,) = days["2030-01-08"]["sessions"]
        self.assertEqual(tuesday["planned"]["session_id"], "thu")
        self.assertEqual(tuesday["moved_from"], "2030-01-10")
        self.assertEqual(tuesday["lift"]["summary"]["omitted"], [])
        self.assertEqual(
            days["2030-01-08"]["moved_sessions"][0]["done_on"], "2030-01-10"
        )

    def test_late_session_matches_after_its_program_ended(self):
        days = self.run_days(
            [self.plan([self.UPPER])],
            [
                (
                    "2030-01-13T10:00:00-08:00",
                    "Thu Jan 10 • Upper",
                    "Bench Press (Barbell)",
                )
            ],
        )
        self.assertIsNone(days["2030-01-13"]["approval_id"])
        self.assertEqual(self.counts(days)["matched"], 1)
        self.assertEqual(self.counts(days)["unknown"], 0)

    def test_session_done_before_the_window_is_not_missing_or_pending(self):
        early = [
            ("2030-01-08T17:30:00-08:00", "Thu Jan 10 • Upper", "Bench Press (Barbell)")
        ]
        for today in ("2030-01-10", "2030-01-12"):
            days = self.run_days([self.plan([self.UPPER])], early, today, "2030-01-10")
            self.assertEqual(days["2030-01-10"]["sessions"], [])
            self.assertEqual(
                days["2030-01-10"]["moved_sessions"][0]["done_on"], "2030-01-08"
            )

    def test_freestyle_workout_matches_by_date_only(self):
        plan = [self.plan([self.LEGS, self.UPPER])]
        days = self.run_days(
            plan, [("2030-01-08T17:30:00-08:00", "Evening workout", "Squat (Barbell)")]
        )
        self.assertEqual(
            days["2030-01-08"]["sessions"][0]["planned"]["session_id"], "tue"
        )
        self.assertNotIn("moved_from", days["2030-01-08"]["sessions"][0])
        days = self.run_days(
            plan, [("2030-01-09T17:30:00-08:00", "Evening workout", "Squat (Barbell)")]
        )
        self.assertEqual(
            self.counts(days),
            {"matched": 0, "unknown": 2, "pending": 0, "unplanned": 1},
        )

    def test_stored_routine_title_matches_without_a_date_in_it(self):
        specs = {
            "tue": spec("Squat (Barbell)", title="Leg day"),
            "thu": spec("Bench Press (Barbell)", title="Push day"),
        }
        days = self.run_days(
            [self.plan([self.LEGS, self.UPPER], specs=specs)],
            [("2030-01-08T17:30:00-08:00", "push  DAY", "Bench Press (Barbell)")],
        )
        self.assertEqual(
            days["2030-01-08"]["sessions"][0]["planned"]["session_id"], "thu"
        )

    def test_reused_session_id_with_a_new_routine_is_a_different_session(self):
        # Upper is done early, so a revision puts Legs in Thursday's slot.
        legs_thu = lift_day("2030-01-10", "thu", "Legs", "Thu, Jan 10")
        specs = {"tue": spec("Squat (Barbell)"), "thu": spec("Squat (Barbell)")}
        days = self.run_days(
            [
                self.plan([self.LEGS, self.UPPER]),
                self.plan(
                    [self.LEGS, legs_thu], "rev2", "2030-01-10T05:00:00+00:00", specs
                ),
            ],
            [
                (
                    "2030-01-08T17:30:00-08:00",
                    "Thu Jan 10 • Upper",
                    "Bench Press (Barbell)",
                ),
                ("2030-01-10T17:30:00-08:00", "Thu Jan 10 • Legs", "Squat (Barbell)"),
            ],
        )
        self.assertEqual(
            self.counts(days),
            {"matched": 2, "unknown": 0, "pending": 0, "unplanned": 0},
        )
        self.assertEqual(
            days["2030-01-08"]["moved_sessions"][0]["rescheduled_to"], "2030-01-10"
        )

    def test_old_routine_opened_on_the_rescheduled_day(self):
        legs_wed = lift_day("2030-01-09", "wed", "Legs", "Wed, Jan 9")
        days = self.run_days(
            [
                self.plan([self.LEGS]),
                self.plan([self.LEGS, legs_wed], "rev2", "2030-01-09T05:00:00+00:00"),
            ],
            [("2030-01-09T17:30:00-08:00", "Tue Jan 8 • Legs", "Squat (Barbell)")],
        )
        self.assertEqual(
            self.counts(days),
            {"matched": 1, "unknown": 0, "pending": 0, "unplanned": 0},
        )
        self.assertEqual(
            days["2030-01-09"]["sessions"][0]["planned"]["session_id"], "wed"
        )

    def test_same_named_lifts_planned_together_still_show_a_miss(self):
        legs_wed = lift_day("2030-01-09", "wed", "Legs", "Wed, Jan 9")
        days = self.run_days(
            [self.plan([self.LEGS, legs_wed])],
            [("2030-01-09T17:30:00-08:00", "Tue Jan 8 • Legs", "Squat (Barbell)")],
        )
        self.assertEqual(self.counts(days)["matched"], 1)
        self.assertEqual(self.counts(days)["unknown"], 1)

    def test_a_repeated_routine_counts_once(self):
        days = self.run_days(
            [self.plan([self.LEGS])],
            [
                ("2030-01-08T17:30:00-08:00", "Tue Jan 8 • Legs", "Squat (Barbell)"),
                ("2030-01-11T17:30:00-08:00", "Tue Jan 8 • Legs", "Squat (Barbell)"),
            ],
        )
        self.assertEqual(
            self.counts(days),
            {"matched": 1, "unknown": 0, "pending": 0, "unplanned": 1},
        )
        self.assertEqual(days["2030-01-08"]["sessions"][0]["status"], "matched")

    def test_revision_after_the_workout_does_not_make_it_missing(self):
        # The swap is recorded that evening: Upper on Tuesday, Legs on Thursday.
        swapped = [
            lift_day("2030-01-08", "thu", "Upper", "Tue, Jan 8"),
            lift_day("2030-01-10", "tue", "Legs", "Thu, Jan 10"),
        ]
        days = self.run_days(
            [
                self.plan([self.LEGS, self.UPPER]),
                self.plan(swapped, "rev2", "2030-01-09T05:00:00+00:00"),
            ],
            [
                (
                    "2030-01-08T17:30:00-08:00",
                    "Thu Jan 10 • Upper",
                    "Bench Press (Barbell)",
                ),
                ("2030-01-10T17:30:00-08:00", "Tue Jan 8 • Legs", "Squat (Barbell)"),
            ],
        )
        done = {"matched": 2, "unknown": 0, "pending": 0, "unplanned": 0}
        self.assertEqual(self.counts(days), done)
        renamed = lift_day("2030-01-08", "tue", "Legs + Core", "Tue, Jan 8")
        days = self.run_days(
            [
                self.plan([self.LEGS]),
                self.plan([renamed], "rev2", "2030-01-09T05:00:00+00:00"),
            ],
            [("2030-01-08T17:30:00-08:00", "Tue Jan 8 • Legs", "Squat (Barbell)")],
        )
        self.assertEqual(self.counts(days), {**done, "matched": 1})

    def test_old_date_in_the_title_does_not_match_what_replaced_it(self):
        legs_thu = lift_day("2030-01-10", "tue", "Legs", "Thu, Jan 10")
        upper_fri = lift_day("2030-01-11", "thu", "Upper", "Fri, Jan 11")
        specs = {
            "tue": spec("Squat (Barbell)", title="Thu Jan 10 • Legs"),
            "thu": spec("Bench Press (Barbell)", title="Fri Jan 11 • Upper"),
        }
        lift = ("Thu Jan 10 • Upper", "Bench Press (Barbell)")
        plans = [
            self.plan([self.UPPER]),
            self.plan(
                [legs_thu, upper_fri], "rev2", "2030-01-09T05:00:00+00:00", specs
            ),
        ]
        days = self.run_days(plans, [("2030-01-11T17:30:00-08:00", *lift)])
        self.assertEqual(
            days["2030-01-11"]["sessions"][0]["planned"]["session_id"], "thu"
        )
        self.assertEqual(days["2030-01-10"]["sessions"][0]["status"], "unknown")

    def test_repeated_undated_routine_takes_the_nearest_open_session(self):
        planned = [
            lift_day("2030-01-07", "mon", "Full body", "Mon, Jan 7"),
            lift_day("2030-01-09", "wed", "Full body", "Wed, Jan 9"),
            lift_day("2030-01-11", "fri", "Full body", "Fri, Jan 11"),
        ]
        specs = {
            s: spec("Squat (Barbell)", title="Full body") for s in ("mon", "wed", "fri")
        }
        days = self.run_days(
            [self.plan(planned, specs=specs)],
            [
                (f"2030-01-{d}T17:30:00-08:00", "Full body", "Squat (Barbell)")
                for d in ("07", "08", "11")
            ],
        )
        self.assertEqual(
            self.counts(days),
            {"matched": 3, "unknown": 0, "pending": 0, "unplanned": 0},
        )
        self.assertEqual(days["2030-01-08"]["sessions"][0]["moved_from"], "2030-01-09")

    def test_reschedules_are_followed_and_a_dropped_one_is_a_miss(self):
        wed = lift_day("2030-01-09", "wed", "Legs", "Wed, Jan 9")
        thu = lift_day("2030-01-10", "thu", "Legs", "Thu, Jan 10")
        first = self.plan([self.LEGS])
        second = self.plan([self.LEGS, wed], "rev2", "2030-01-09T05:00:00+00:00")
        third = self.plan([self.LEGS, wed, thu], "rev3", "2030-01-10T05:00:00+00:00")
        days = self.run_days(
            [first, second, third],
            [("2030-01-10T17:30:00-08:00", "Tue Jan 8 • Legs", "Squat (Barbell)")],
        )
        self.assertEqual(
            self.counts(days),
            {"matched": 1, "unknown": 0, "pending": 0, "unplanned": 0},
        )
        self.assertEqual(
            days["2030-01-08"]["moved_sessions"][0]["rescheduled_to"], "2030-01-10"
        )
        dropped = self.plan([self.LEGS], "rev3", "2030-01-09T17:00:00+00:00")
        days = self.run_days([first, second, dropped], [])
        self.assertEqual(self.counts(days)["unknown"], 1)

    def test_next_weeks_usual_session_is_not_a_reschedule(self):
        next_legs = lift_day("2030-01-15", "tue2", "Legs", "Tue, Jan 15")
        longer = self.plan([self.LEGS, next_legs], "rev2", "2030-01-09T17:00:00+00:00")
        longer["plan"]["target_end"] = "2030-01-19"
        days = self.run_days(
            [self.plan([self.LEGS]), longer],
            [("2030-01-15T17:30:00-08:00", "Tue Jan 15 • Legs", "Squat (Barbell)")],
            today="2030-01-16",
        )
        self.assertEqual(days["2030-01-08"]["sessions"][0]["status"], "unknown")
        self.assertEqual(self.counts(days)["matched"], 1)

    def test_readback_covers_replaced_plans_and_edits_before_a_late_session(self):
        first = self.plan([self.UPPER])
        second = self.plan([self.UPPER], "rev2", "2030-01-12T05:00:00+00:00")
        for plan, routine in ((first, "r1"), (second, "r2")):
            plan["implementation_state"]["hevy_routines"] = {
                "routines": {"thu": routine}
            }
        weeks = {"rev1": first, "rev2": second}
        programs, _ = programs_from_state(weeks, {})
        self.assertEqual(
            adherence.needed_routine_ids(programs, date(2030, 1, 6), date(2030, 1, 13)),
            ["r1", "r2"],
        )
        start = "2030-01-11T17:30:00-08:00"
        items = group_workouts(
            [workout("hevy", "w", "strength", start, 60, "Thu Jan 10 • Upper")],
            lift_sets("w", start, [("Bench Press (Barbell)", [(100, 8)])]),
        )
        routine = {
            **spec("Bench Press (Barbell)"),
            "updated_at": "2030-01-11T16:00:00Z",
        }
        days = compare(
            {"approved_coaching_weeks": weeks, "approved_program_history_v1": {}},
            {"r1": {"status": "ok", "routine": routine}},
            first=date(2030, 1, 6),
            today=date(2030, 1, 13),
            now=datetime(2030, 1, 13, 20, tzinfo=UTC),
            items=items,
        )
        lift = days["2030-01-11"]["sessions"][0]["lift"]
        self.assertEqual(lift["prescription"]["status"], "available")


class ProgressionTests(unittest.TestCase):
    def lift(self, identity, start, exercises):
        row = workout("hevy", identity, "strength", start, 45)
        return group_workouts([row], lift_sets(identity, start, exercises))[0]

    def test_best_working_set_by_week_with_progress_stall_and_mixed(self):
        items = [
            self.lift(
                "w1",
                "2026-11-03T18:00:00-08:00",
                [
                    ("Bench Press (Barbell)", [(135, 5, "warmup"), (125, 15)]),
                    ("Seated Calf Raise", [(100, 15)]),
                    ("Triceps Dip", [(None, 12)]),
                ],
            ),
            self.lift(
                "w2",
                "2026-11-17T18:00:00-08:00",
                [
                    ("Bench Press (Barbell)", [(115, 15), (115, 14)]),
                    ("Seated Calf Raise", [(100, 15)]),
                    ("Triceps Dip", [(None, 16)]),
                ],
            ),
            self.lift(
                "w3a",
                "2026-11-23T18:00:00-08:00",
                [
                    ("Bench Press (Barbell)", [(115, 15)]),
                    ("Seated Calf Raise", [(100, 15)]),
                ],
            ),
            self.lift(
                "w3b",
                "2026-11-25T18:00:00-08:00",
                [
                    ("Bench Press (Barbell)", [(120, 16)] * 3),
                    ("Seated Calf Raise", [(110, 12)]),
                ],
            ),
        ]
        result = {
            r["titles"][0]: r for r in progression(items, date(2026, 11, 2), LA, LIB)
        }
        bench = result["Bench Press (Barbell)"]
        self.assertEqual(
            [w["week_start"] for w in bench["weeks"]],
            ["2026-11-02", "2026-11-16", "2026-11-23"],
        )
        self.assertEqual(
            bench["weeks"][0]["best_working_set"]["weight_lb"], 125.0
        )  # warmup 135 ignored
        self.assertEqual(
            [w["change_vs_previous_week_performed"] for w in bench["weeks"]],
            ["first_week_in_window", "regressed", "progressed"],
        )
        self.assertEqual(bench["weeks"][2]["working_sets"], 4)
        self.assertEqual(bench["weeks"][2]["sessions"], 2)
        self.assertEqual(
            result["Seated Calf Raise"]["weeks"][2][
                "change_vs_previous_week_performed"
            ],
            "mixed",
        )
        self.assertEqual(
            result["Triceps Dip"]["weeks"][1]["change_vs_previous_week_performed"],
            "progressed",
        )
        stalled = [
            self.lift(
                f"s{i}",
                f"2026-11-{2 + 7 * i:02d}T18:00:00-08:00",
                [("Lat Pulldown (Cable)", [(110, 15)])],
            )
            for i in range(3)
        ]
        (row,) = progression(stalled, date(2026, 11, 2), LA, LIB)
        self.assertEqual(row["trend"], "stalled_last_3_weeks_performed")


class QueryHookTests(unittest.TestCase):
    def test_adherence_and_progression_resources_are_read_only_receipted_queries(self):
        rows, sets = rows_and_sets()
        db = FakeDB(
            [
                None,
                {"home_tz": LA},
                rows,
                sets,
                {
                    "weeks": state()["approved_coaching_weeks"],
                    "history": state()["approved_program_history_v1"],
                },
                [],
            ]
        )
        result = TrainerQueries(db, "alex").query("adherence", days=9, now=NOW)
        self.assertEqual(result["receipt"]["query"], "adherence")
        self.assertEqual(result["window"]["first_date"], "2026-11-18")
        self.assertIn("approval:rebuild-rev1", result["provenance"]["record_refs"])
        self.assertIsNone(result["data"]["hevy_routine_readback"])
        sql = " ".join(call[0] for call in db.c.calls)
        self.assertNotIn("UPDATE", sql.upper())
        self.assertNotIn("INSERT", sql.upper())
        db = FakeDB([None, {"home_tz": LA}, rows, sets, []])
        result = TrainerQueries(db, "alex").query("progression", days=28, now=NOW)
        self.assertEqual(result["window"]["week_start_day"], "Monday")
        self.assertTrue(result["data"]["exercises"])


if __name__ == "__main__":
    unittest.main()
