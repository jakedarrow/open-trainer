from datetime import datetime, timedelta, timezone
import unittest

from trainer import exercise_library
from trainer.exercise_selection import shortlist
from trainer.injury_phases import (
    InjuryPhaseError,
    InjuryPhaseStore,
    active_concerns,
    eligibility,
    phase_constraints,
    records,
    transition,
    untracked_signals,
    validate,
)
from tests.test_exercise_selection import environment
from tests.test_trainer_queries import Cursor, FakeDB
from trainer.trainer_queries import TrainerQueries
from trainer.training_strategy import digest

LIB = exercise_library.load()
DAY0 = datetime(2026, 11, 1, 18, tzinfo=timezone.utc)
SHOULDER = {
    "label": "Right shoulder pinch",
    "region": "shoulder_glenohumeral",
    "side": "right",
    "signal_ids": ["intake-1"],
    "loads": {"exercise_ids": ["ex_bench_press", "ex_triceps_dip"]},
}


def req(action, state, **extra):
    record = records(state).get("right_shoulder")
    return validate(
        {
            "version": 1,
            "athlete_id": "alex",
            "action": action,
            "concern_id": "right_shoulder",
            "approval_source": "Chat: test",
            "reason": "test",
            "expected_hash": digest(record) if record else None,
            **extra,
        },
        "alex",
        LIB,
    )


def session(n, pain=1, worse=False):
    return {
        "workout_ref": f"workout:hevy:w{n}",
        "feedback_ref": f"feedback:f{n}",
        "pain_0_10": pain,
        "next_morning_worse": worse,
    }


def verified(dates, loads=("ex_bench_press",)):
    return {
        "workouts": {
            f"workout:hevy:w{n}": {"date": d, "loads": list(loads)}
            for n, d in dates.items()
        },
        "feedback_refs": {f"feedback:f{n}" for n in dates} | {"feedback:rest"},
        # Each lift's own check-in, answered about the shoulder.
        "checkins": {
            f"feedback:f{n}": {
                "workout_refs": [f"workout:hevy:w{n}"],
                "answered": ["right_shoulder"],
            }
            for n in dates
        },
    }


def started(phase="protect"):
    state, _ = transition(
        {"other": 1},
        req("start", {}, start={**SHOULDER, "phase": phase}),
        DAY0,
        verified({}),
    )
    return state


class PhaseTransitionTests(unittest.TestCase):
    def test_start_preserves_unrelated_state_and_protect_excludes_loading(self):
        state = started()
        self.assertEqual(state["other"], 1)
        rules = phase_constraints(state)
        self.assertEqual(rules[0]["action"], "exclude")
        env = environment()
        env["constraints"] = rules
        result = shortlist(LIB, env, patterns=("horizontal_push", "dip"))
        self.assertIn("ex_bench_press", [c["exercise_id"] for c in result["excluded"]])
        self.assertIn(
            "ex_db_bench_press", [c["exercise_id"] for c in result["eligible"]]
        )

    def test_time_alone_never_advances(self):
        state = started("reintroduce")
        later = DAY0 + timedelta(days=60)
        with self.assertRaises(InjuryPhaseError) as e:
            transition(state, req("advance", state), later, verified({}))
        self.assertIn("tolerated_sessions_required", str(e.exception))

    def test_minimum_days_enforced_even_with_evidence(self):
        state = started("reintroduce")
        r = req("advance", state, sessions=[session(1), session(2)])
        with self.assertRaises(InjuryPhaseError) as e:
            transition(
                state,
                r,
                DAY0 + timedelta(days=3),
                verified({1: "2026-11-02", 2: "2026-11-03"}),
            )
        self.assertIn("min_days_not_met", str(e.exception))

    def test_advance_with_tolerated_loaded_sessions(self):
        state = started("reintroduce")
        r = req("advance", state, sessions=[session(1), session(2)])
        updated, result = transition(
            state,
            r,
            DAY0 + timedelta(days=8),
            verified({1: "2026-11-03", 2: "2026-11-06"}),
        )
        self.assertEqual(result["phase"], "rebuild")
        self.assertEqual(phase_constraints(updated)[0]["action"], "caution")
        self.assertEqual(
            updated["injury_phases_v1"]["history"][-1]["evidence"][0][
                "loaded_exercises"
            ],
            ["ex_bench_press"],
        )
        self.assertEqual(
            transition(updated, r, DAY0 + timedelta(days=8), verified({}))[1]["status"],
            "already_applied",
        )

    def test_untolerated_unloaded_or_unknown_sessions_rejected(self):
        state = started("reintroduce")
        later = DAY0 + timedelta(days=8)
        dates = {1: "2026-11-03", 2: "2026-11-06"}
        cases = [
            (
                [session(1, pain=5), session(2)],
                verified(dates),
                "session_not_tolerated",
            ),
            (
                [session(1, worse=True), session(2)],
                verified(dates),
                "session_not_tolerated",
            ),
            (
                [session(1), session(2)],
                verified(dates, loads=()),
                "session_did_not_load_concern",
            ),
            ([session(1), session(3)], verified(dates), "unknown_workout"),
            (
                [session(1), session(2)],
                verified({1: "2026-10-20", 2: "2026-11-06"}),
                "session_before_phase_start",
            ),
        ]
        for sessions, facts, reason in cases:
            with self.subTest(reason=reason), self.assertRaises(InjuryPhaseError) as e:
                transition(
                    state, req("advance", state, sessions=sessions), later, facts
                )
            self.assertIn(reason, str(e.exception))

    def test_protect_needs_a_tolerated_report_not_silence(self):
        state = started()
        later = DAY0 + timedelta(days=8)
        with self.assertRaises(InjuryPhaseError):
            transition(state, req("advance", state), later, verified({}))
        r = req(
            "advance",
            state,
            pain_reports=[{"feedback_ref": "feedback:rest", "pain_0_10": 0}],
        )
        self.assertEqual(
            transition(state, r, later, verified({}))[1]["phase"], "reintroduce"
        )

    def test_flare_regresses_and_cleared_can_reopen(self):
        state = started("rebuild")
        back, result = transition(
            state, req("regress", state, to_phase="protect"), DAY0, verified({})
        )
        self.assertEqual(result["phase"], "protect")
        with self.assertRaises(InjuryPhaseError):
            transition(
                back, req("regress", back, to_phase="rebuild"), DAY0, verified({})
            )

    def test_attested_clearance_needs_one_tolerated_loaded_session(self):
        state = started("rebuild")
        with self.assertRaises(InjuryPhaseError):
            transition(state, req("clear_attested", state), DAY0, verified({}))
        r = req("clear_attested", state, sessions=[session(1)])
        cleared, result = transition(state, r, DAY0, verified({1: "2026-11-01"}))
        self.assertEqual(result["phase"], "cleared")
        self.assertEqual(
            records(cleared)["right_shoulder"]["clearance_basis"], "user_attested"
        )
        self.assertEqual(active_concerns(cleared["injury_phases_v1"]), [])
        self.assertEqual(phase_constraints(cleared), [])
        reopened, _ = transition(
            cleared, req("regress", cleared, to_phase="reintroduce"), DAY0, verified({})
        )
        self.assertNotIn("cleared_on", records(reopened)["right_shoulder"])
        self.assertEqual(
            [c["id"] for c in active_concerns(reopened["injury_phases_v1"])],
            ["right_shoulder"],
        )

    def test_stale_basis_and_bad_requests_rejected(self):
        state = started()
        stale = dict(req("regress", state, to_phase="protect"), expected_hash="old")
        with self.assertRaises(InjuryPhaseError):
            transition(state, stale, DAY0, verified({}))
        with self.assertRaises(InjuryPhaseError):
            req("start", {}, start={**SHOULDER, "loads": {"exercise_ids": ["ex_nope"]}})
        with self.assertRaises(InjuryPhaseError):
            req(
                "advance",
                state,
                sessions=[{"workout_ref": "workout:hevy:w1", "pain_0_10": 1}],
            )

    def test_eligibility_reports_what_is_missing(self):
        state = started("rebuild")
        info = eligibility(
            records(state)["right_shoulder"],
            (DAY0 + timedelta(days=5)).date(),
            ["workout:hevy:w1"],
        )
        self.assertEqual(
            (info["next_phase"], info["time_met"], info["sessions_available"]),
            ("cleared", False, False),
        )


class ActiveConcernTests(unittest.TestCase):
    """the tracker alone decides which concerns are active."""

    def test_active_concerns_are_tracked_records_not_cleared(self):
        book = {
            "records": {
                "left_elbow": {
                    "concern_id": "left_elbow",
                    "label": "Left elbow ache",
                    "region": "elbow_joint",
                    "side": "left",
                    "signal_ids": ["feedback:abc"],
                    "phase": "protect",
                },
                "right_shoulder": {
                    "concern_id": "right_shoulder",
                    "label": "Right shoulder pinch",
                    "region": "shoulder_glenohumeral",
                    "side": "right",
                    "signal_ids": ["intake-1"],
                    "phase": "cleared",
                },
            }
        }
        active = active_concerns(book)
        self.assertEqual([c["id"] for c in active], ["left_elbow"])
        self.assertEqual(
            {k: active[0][k] for k in ("canonical_region", "side", "status")},
            {"canonical_region": "elbow_joint", "side": "left", "status": "active"},
        )
        self.assertEqual(active_concerns({}), [])
        self.assertEqual(active_concerns(None), [])

    def test_untracked_signal_rows_are_proposals_not_active(self):
        book = started("rebuild")["injury_phases_v1"]
        rows = [{"id": "intake-1"}, {"id": "hevy-knee"}]
        self.assertEqual(untracked_signals(book, rows), [{"id": "hevy-knee"}])
        self.assertEqual([c["id"] for c in active_concerns(book)], ["right_shoulder"])


class InjuriesQueryTests(unittest.TestCase):
    def test_injuries_lists_tracked_eligibility_and_untracked_concerns(self):
        state = started("rebuild")["injury_phases_v1"]
        active = [
            {
                "id": "intake-1",
                "canonical_region": "shoulder_glenohumeral",
                "side": "right",
            },
            {"id": "chat-elbow", "canonical_region": "elbow_joint", "side": "right"},
        ]
        lifts = [
            {
                "external_id": "w1",
                "day": "2026-11-03",
                "exercise_title": "Bench Press (Barbell)",
            },
            {
                "external_id": "w2",
                "day": "2026-11-04",
                "exercise_title": "Leg Press (Machine)",
            },
        ]
        review = {
            "sessions": {
                "s1": {
                    "kind": "lift",
                    "local_day": "2026-11-03",
                    "aliases": ["apple_health:a1", "hevy:w1"],
                    "tracked_concerns": [
                        {
                            "concern_id": "right_shoulder",
                            "part": "right shoulder",
                            "phase": "rebuild",
                            "pain_limit": 3,
                            "loaded_exercises": ["ex_bench_press"],
                        }
                    ],
                    "feedback": [
                        {
                            "phase": "post",
                            "text": "Shoulder 1/10",
                            "concern_ids": ["right_shoulder"],
                        },
                        {"phase": "post", "text": "unrelated"},
                    ],
                }
            }
        }
        db = FakeDB(
            [
                None,
                {"home_tz": "UTC"},
                {"value": state},
                active,
                lifts,
                # An Apple Health run doesn't load the shoulder, so it isn't counted.
                [
                    {
                        "external_id": "run1",
                        "workout_type": "Running",
                        "day": "2026-11-04",
                    }
                ],
                {"value": review},
                [],
            ]
        )
        data = TrainerQueries(db, "alex").query(
            "injuries", now=DAY0 + timedelta(days=5)
        )["data"]
        self.assertEqual(
            data["tracked"][0]["eligibility"]["loaded_sessions_since_phase_start"],
            ["workout:hevy:w1"],
        )
        # check-ins that asked about the concern, as refs the tracker can cite.
        self.assertEqual(
            data["tracked"][0]["checkin_evidence"],
            [
                {
                    "workout_ref": "workout:hevy:w1",
                    "citable": True,
                    "feedback_ref": "feedback:s1",
                    "date": "2026-11-03",
                    "kind": "lift",
                    "phase_when_asked": "rebuild",
                    "loaded_exercises": ["ex_bench_press"],
                    "responses": [{"phase": "post", "text": "Shoulder 1/10"}],
                }
            ],
        )
        self.assertEqual([x["id"] for x in data["untracked_signals"]], ["chat-elbow"])
        self.assertEqual(data["active_concern_ids"], ["right_shoulder"])
        self.assertTrue(
            all(
                sql.lstrip().startswith(("SELECT", "SET TRANSACTION"))
                for sql, _ in db.c.calls
            )
        )


ANKLE_DAY0 = datetime(2026, 11, 28, 18, tzinfo=timezone.utc)
ANKLE = {
    "label": "Right ankle after long run",
    "region": "ankle_joint",
    "side": "right",
    "signal_ids": ["chat-ankle"],
    "loads": {"joint_stress_points": ["ankle_ligaments", "ankle_anterior"]},
    "phase": "rebuild",
}
RUN_DAYS = {1: "2026-11-30", 2: "2026-12-03", 3: "2026-12-07", 4: "2026-12-08"}
TOLERATED = (1, 2, 3)  # run4's check-in never answered about the ankle


def ankle_req(action, state, **extra):
    record = records(state).get("right_ankle")
    return validate(
        {
            "version": 1,
            "athlete_id": "alex",
            "action": action,
            "concern_id": "right_ankle",
            "approval_source": "Chat: test",
            "reason": "test",
            "expected_hash": digest(record) if record else None,
            **extra,
        },
        "alex",
        LIB,
    )


def checkin(alias, kind, answered=("right_ankle",)):
    return {
        "kind": kind,
        "aliases": [alias],
        "feedback": [
            {"phase": "post", "text": "Effort 4"},
            {"phase": "post", "text": "ankle 1/10", "concern_ids": list(answered)},
        ],
    }


def ankle_state():
    state, _ = transition(
        {}, ankle_req("start", {}, start=ANKLE), ANKLE_DAY0, {"workouts": {}}
    )
    state["post_workout_review_v1"] = {
        "sessions": {
            **{f"r{n}": checkin(f"apple_health:run{n}", "run") for n in TOLERATED},
            "r4": checkin("apple_health:run4", "run", answered=()),
            "l1": checkin("hevy:lift1", "lift"),
        }
    }
    return state


def run_session(n, feedback=None, pain=1):
    return {
        "workout_ref": f"workout:apple_health:run{n}",
        "feedback_ref": f"feedback:{feedback or f'r{n}'}",
        "pain_0_10": pain,
        "next_morning_worse": False,
    }


def run_rows(*ns, workout_type="Running"):
    return [
        {"external_id": f"run{n}", "workout_type": workout_type, "day": RUN_DAYS[n]}
        for n in ns
    ]


class RunEvidenceTests(unittest.TestCase):
    """an Apple Health run can be cited as a loaded session for a concern;
    a lift, like a run, only with its own check-in."""

    later = ANKLE_DAY0 + timedelta(days=15)

    def apply(self, state, sessions, responses):
        """Verify the cited evidence through the store (fake Neon), then transition."""
        request = ankle_req("advance", state, sessions=sessions)
        cursor = Cursor([{"home_tz": "UTC"}, *responses])
        facts = InjuryPhaseStore(None, "alex", LIB).verify(cursor, state, request)
        return transition(state, request, self.later, facts), cursor

    def test_tolerated_runs_advance_the_ankle(self):
        state = ankle_state()
        (updated, result), cursor = self.apply(
            state, [run_session(n) for n in TOLERATED], [run_rows(*TOLERATED)]
        )
        self.assertEqual(result["phase"], "cleared")
        self.assertEqual(
            records(updated)["right_ankle"]["clearance_basis"], "phase_criteria"
        )
        evidence = updated["injury_phases_v1"]["history"][-1]["evidence"]
        self.assertEqual(
            [(e["workout_ref"], e["loaded_exercises"]) for e in evidence],
            [(f"workout:apple_health:run{n}", ["ex_running_trail"]) for n in TOLERATED],
        )
        sql, params = cursor.calls[-1]
        self.assertIn("source='apple_health'", sql)
        self.assertEqual(params[-1], ["run1", "run2", "run3"])

    def test_lift_that_does_not_load_the_ankle_is_rejected(self):
        state = ankle_state()
        bench = [
            {
                "external_id": "lift1",
                "day": "2026-12-01",
                "exercise_title": "Bench Press (Barbell)",
            }
        ]
        lift = {
            "workout_ref": "workout:hevy:lift1",
            "feedback_ref": "feedback:l1",
            "pain_0_10": 0,
            "next_morning_worse": False,
        }
        with self.assertRaises(InjuryPhaseError) as e:
            self.apply(
                state, [run_session(1), run_session(2), lift], [bench, run_rows(1, 2)]
            )
        self.assertIn(
            "session_did_not_load_concern:workout:hevy:lift1", str(e.exception)
        )

    def test_run_pain_report_must_be_its_own_checkin_answer(self):
        state = ankle_state()
        cases = [
            # Another run's check-in isn't this run's pain report.
            (1, run_session(1, feedback="r2"), "feedback_not_for_session"),
            # A check-in the athlete never answered about the ankle has no pain report for it.
            (4, run_session(4), "no_checkin_answer_for_concern"),
            (1, run_session(1, pain=5), "session_not_tolerated"),
        ]
        for n, cited, reason in cases:
            with self.subTest(reason=reason), self.assertRaises(InjuryPhaseError) as e:
                self.apply(state, [cited], [run_rows(n)])
            self.assertIn(reason, str(e.exception))

    def test_run_without_an_answer_about_the_ankle_never_advances_it(self):
        """No inference of symptom clearance from missing responses (AGENTS.md)."""
        state = ankle_state()
        sessions = state["post_workout_review_v1"]["sessions"]
        # Expired with no reply at all.
        sessions["r1"].update(feedback=[], review_status="expired")
        # Replied, but not about the ankle.
        sessions["r2"]["feedback"] = [{"phase": "post", "text": "Effort 4, felt good"}]
        for n in (1, 2):
            with self.subTest(run=n), self.assertRaises(InjuryPhaseError) as e:
                self.apply(
                    state,
                    [run_session(n, pain=0), run_session(3)],
                    [run_rows(n, 3)],
                )
            self.assertIn(
                f"no_checkin_answer_for_concern:workout:apple_health:run{n}",
                str(e.exception),
            )
        self.assertEqual(records(state)["right_ankle"]["phase"], "rebuild")

    def test_lift_pain_report_must_be_its_own_checkin_answer(self):
        """a lift, like a run, is paired only with its own check-in."""
        state = ankle_state()
        sessions = state["post_workout_review_v1"]["sessions"]
        # Lift check-ins carry both aliases once Hevy merges into Apple Health's.
        sessions["l1"]["aliases"] = ["apple_health:lift1", "hevy:lift1"]
        sessions["l2"] = checkin("hevy:lift2", "lift", answered=())
        squat = [
            {"external_id": "lift1", "day": "2026-12-01", "exercise_title": t}
            for t in ("Pistol Squat", "Bench Press (Barbell)")
        ]

        def lift(feedback, ref="workout:hevy:lift1"):
            return {
                "workout_ref": ref,
                "feedback_ref": feedback,
                "pain_0_10": 0,
                "next_morning_worse": False,
            }

        cases = [
            # Another workout's check-in, a run's or a lift's, isn't this lift's report.
            (lift("feedback:r1"), "feedback_not_for_session:workout:hevy:lift1"),
            (lift("feedback:l2"), "feedback_not_for_session:workout:hevy:lift1"),
            # Its own check-in, but the athlete never answered it about the ankle.
            (
                lift("feedback:l2", ref="workout:hevy:lift2"),
                "no_checkin_answer_for_concern:workout:hevy:lift2",
            ),
        ]
        rows = squat + [
            {
                "external_id": "lift2",
                "day": "2026-12-02",
                "exercise_title": "Pistol Squat",
            }
        ]
        for cited, reason in cases:
            with self.subTest(reason=reason), self.assertRaises(InjuryPhaseError) as e:
                self.apply(state, [cited, run_session(1)], [rows, run_rows(1)])
            self.assertIn(reason, str(e.exception))
        # Its own answered check-in counts the lift alongside two runs.
        (updated, result), _ = self.apply(
            state,
            [lift("feedback:l1"), run_session(1), run_session(2)],
            [squat, run_rows(1, 2)],
        )
        self.assertEqual(result["phase"], "cleared")
        evidence = updated["injury_phases_v1"]["history"][-1]["evidence"]
        self.assertEqual(evidence[0]["workout_ref"], "workout:hevy:lift1")
        self.assertEqual(evidence[0]["loaded_exercises"], ["ex_pistol_squat"])

    def test_one_run_with_two_apple_health_rows_counts_once(self):
        state = ankle_state()
        state["post_workout_review_v1"]["sessions"]["r1"]["aliases"].append(
            "apple_health:run1dup"
        )
        dup = {**run_session(1), "workout_ref": "workout:apple_health:run1dup"}
        rows = run_rows(1, 2) + [
            {"external_id": "run1dup", "workout_type": "Running", "day": RUN_DAYS[1]}
        ]
        with self.assertRaises(InjuryPhaseError) as e:
            self.apply(state, [run_session(1), dup, run_session(2)], [rows])
        self.assertIn("duplicate_session_evidence", str(e.exception))

    def test_apple_health_workout_that_is_not_a_run_loads_nothing(self):
        state = ankle_state()
        with self.assertRaises(InjuryPhaseError) as e:
            self.apply(state, [run_session(1)], [run_rows(1, workout_type="Walking")])
        self.assertIn("session_did_not_load_concern", str(e.exception))

    def test_injuries_counts_runs_and_marks_run_checkins_citable(self):
        state = ankle_state()
        review = state.pop("post_workout_review_v1")
        review["sessions"]["r1"]["aliases"].append("apple_health:run1dup")
        for sid in review["sessions"]:
            review["sessions"][sid].update(
                local_day="2026-11-30",
                tracked_concerns=[
                    {
                        "concern_id": "right_ankle",
                        "part": "right ankle",
                        "phase": "rebuild",
                        "pain_limit": 3,
                        "loaded_exercises": ["ex_running_trail"],
                    }
                ],
            )
        db = FakeDB(
            [
                None,
                {"home_tz": "UTC"},
                {"value": state["injury_phases_v1"]},
                [],
                [],
                run_rows(1, 2)
                + [
                    {
                        "external_id": "run1dup",
                        "workout_type": "Running",
                        "day": "2026-11-30",
                    }
                ]
                + [
                    {
                        "external_id": "old",
                        "workout_type": "Running",
                        "day": "2026-11-20",
                    }
                ],
                {"value": review},
                [],
            ]
        )
        data = TrainerQueries(db, "alex").query("injuries", now=self.later)["data"]
        ankle = data["tracked"][0]
        self.assertEqual(
            ankle["eligibility"]["loaded_sessions_since_phase_start"],
            ["workout:apple_health:run1", "workout:apple_health:run2"],
        )
        self.assertEqual(
            {e["workout_ref"]: e["citable"] for e in ankle["checkin_evidence"]},
            {
                "workout:apple_health:run1": True,
                "workout:apple_health:run2": True,
                "workout:apple_health:run3": True,
                "workout:apple_health:run4": True,
                "workout:hevy:lift1": True,
            },
        )

    def test_injuries_counts_a_run_and_lift_sharing_a_checkin_once(self):
        state = ankle_state()
        review = {
            "sessions": {
                "s1": checkin("apple_health:run1", "lift"),
                "r2": checkin("apple_health:run2", "run"),
            }
        }
        review["sessions"]["s1"]["aliases"].append("hevy:lift1")
        lift = [
            {
                "external_id": "lift1",
                "day": RUN_DAYS[1],
                "exercise_title": "Pistol Squat",
            }
        ]
        db = FakeDB(
            [
                None,
                {"home_tz": "UTC"},
                {"value": state["injury_phases_v1"]},
                [],
                lift,
                run_rows(1, 2),
                {"value": review},
                [],
            ]
        )
        data = TrainerQueries(db, "alex").query("injuries", now=self.later)["data"]
        self.assertEqual(
            data["tracked"][0]["eligibility"]["loaded_sessions_since_phase_start"],
            ["workout:apple_health:run2", "workout:hevy:lift1"],
        )


if __name__ == "__main__":
    unittest.main()
