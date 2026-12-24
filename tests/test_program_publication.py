import copy
from contextlib import contextmanager, redirect_stderr
from datetime import datetime, timezone
import io
import json
import unittest
from urllib.parse import urlparse, parse_qs
from zoneinfo import ZoneInfo

from trainer.coaching_publication import (
    KEY,
    PublicationError,
    PublicationStore,
    abandon,
    calendar_reads,
    canonical_event,
    claim,
    current_approval,
    event_hash,
    pending_summary,
    preview,
    publication_status,
    stage,
    verify,
)
from trainer.program_publication import (
    HevyClient,
    PlanError,
    build_plan,
    finalize_plan,
    hevy_sets,
    hevy_weight_kg,
    publication_receipt,
    routine_mismatches,
    sync_hevy,
    watch_run_id,
)
from trainer.running_workout_delivery import read_running_workouts

NOW = datetime(2026, 10, 28, 12, tzinfo=timezone.utc)
Z = "America/Los_Angeles"
MACRO = dict(plan_id="macro", revision=2, block_id="base")
CATALOG = [
    dict(id="T-BENCH", title="Bench Press (Barbell)"),
    dict(id="T-ROW", title="Seated Cable Row - V Grip (Cable)"),
    dict(id="T-LAT", title="Lateral Raise (Dumbbell)"),
    dict(id="T-SLED", title="Sled Push/Pull"),
    dict(id="T-BACK", title="Back Extension (Hyperextension)"),
]
PACE = dict(fastest_seconds_per_mile=570, slowest_seconds_per_mile=1800)


def timed(summary, day, start, end, desc="Prescription. Stop for pain."):
    return dict(
        summary=summary,
        description=desc,
        visibility="private",
        transparency="opaque",
        start={"dateTime": f"{day}T{start}:00-07:00", "timeZone": Z},
        end={"dateTime": f"{day}T{end}:00-07:00", "timeZone": Z},
    )


def day(sid, kind, event, event_id, date):
    return dict(
        session_id=sid,
        kind=kind,
        zone=Z,
        calendar_id="primary",
        event_id=event_id,
        track_completion=kind in ("run", "lift"),
        event=event,
        date=date,
        verified_event_hash="x",
    )


def old_run(sid, at, wid=None):
    return dict(
        id=wid or watch_run_id("alex", sid),
        title="Run/walk",
        scheduled_at=at,
        timezone=Z,
        warmup_seconds=300,
        cooldown_seconds=300,
        instructions="Easy.",
        condition="Only if it felt good.",
        intervals=[dict(work_seconds=240, recovery_seconds=60, repetitions=4)],
    )


def state():
    days = [
        day(
            "oct27-run",
            "run",
            timed("PT - Run – Tue", "2026-10-27", "17:45", "18:20"),
            "ev-27",
            "2026-10-27",
        ),
        day(
            "oct29-lift",
            "lift",
            timed("PT - Lift – Thu", "2026-10-29", "18:30", "19:15"),
            "ev-29",
            "2026-10-29",
        ),
        day(
            "oct30-run",
            "run",
            timed("PT - Run – Fri", "2026-10-30", "17:45", "18:20"),
            "ev-30",
            "2026-10-30",
        ),
    ]
    watch = dict(
        version=1,
        approval_id="old-approval",
        week_start="2026-10-25",
        week_end="2026-10-31",
        workouts=[
            old_run("oct27-run", "2026-10-27T17:45:00-07:00"),
            old_run(
                "oct30-run",
                "2026-10-30T17:45:00-07:00",
                wid="0699700c-69d2-5daf-933d-388b7d93fa8d",
            ),
        ],
    )
    approval = dict(
        approval_id="old-approval",
        status="approved",
        program_id="prog-old",
        revision=1,
        plan=dict(target_start="2026-10-25", target_end="2026-10-31", days=days),
        implementation_state=dict(
            watch_running_workouts=watch,
            hevy_routines=dict(
                folder_id=11,
                routines={"oct29-lift": "routine-29"},
                routine_specs={
                    "oct29-lift": dict(
                        captured_at="2026-10-20T00:00:00+00:00",
                        routine_id="routine-29",
                        exercises=[],
                    )
                },
            ),
        ),
    )
    return dict(
        athlete_goals_v1={
            "macrocycle_plan": dict(
                plan_id="macro", revision=2, current_block_id="base"
            )
        },
        approved_coaching_weeks={"2026-10-25": approval},
        current_approved_coaching_week="2026-10-25",
        unrelated={"keep": True},
    )


def lift_spec(title="Sun Nov 1 • Upper", bench_lb=130):
    return dict(
        title=title,
        exercises=[
            dict(
                title="Sled Push/Pull",
                sets=3,
                duration_seconds=60,
                rest_seconds=60,
                notes="Warm-up.",
            ),
            dict(
                title="Barbell Bench Press",
                sets=3,
                rep_range=[8, 12],
                weight_lb=bench_lb,
                rest_seconds=60,
                superset="A",
                notes="Exhale through the press.",
            ),
            dict(
                title="Seated Cable Row - V Grip (Cable)",
                sets=3,
                rep_range=[10, 12],
                weight_lb=100,
                rest_seconds=60,
                superset="A",
            ),
            dict(
                title="Lateral Raise (Dumbbell)",
                sets=[dict(reps=15, weight_lb=10), dict(reps=12, weight_lb=12.5)],
                rest_seconds=45,
                superset="B",
            ),
            dict(
                title="Back Extension (Hyperextension)",
                sets=2,
                reps=15,
                rest_seconds=45,
                superset="B",
            ),
        ],
    )


def plan(**changes):
    p = dict(
        version=1,
        athlete_id="alex",
        program_id="prog-new",
        revision=1,
        title="Next week",
        target_start="2026-10-28",
        target_end="2026-11-01",
        approval_source='Chat: "Publish it"',
        source_approval_id="old-approval",
        source_macrocycle=MACRO,
        destinations=["calendar", "hevy", "watch"],
        zone=Z,
        hevy=dict(folder_title="Current Week (Oct 28 - Nov 1)"),
        watch=dict(
            defaults=dict(
                warmup_seconds=300,
                cooldown_seconds=360,
                work_pace_limit=PACE,
                instructions="Walk 5 min warm-up; jogs at full-sentence pace.",
            )
        ),
        sessions=[
            dict(
                session_id="oct31-long-run",
                kind="run",
                track_completion=True,
                event=dict(
                    summary="PT - Long run – Sat",
                    description="42 min run/walk. Stop for pain.",
                    date="2026-10-31",
                    start_time="10:00",
                    end_time="10:45",
                ),
                watch_run=dict(
                    condition="Only if Friday felt good.",
                    intervals=[
                        dict(work_seconds=420, recovery_seconds=60, repetitions=3),
                        dict(work_seconds=420, recovery_seconds=0, repetitions=1),
                    ],
                ),
            ),
            dict(
                session_id="nov01-lift",
                kind="lift",
                track_completion=True,
                event=dict(
                    summary="PT - Upper – Sun",
                    description="Upper body lift.",
                    date="2026-11-01",
                    start_time="10:00",
                    end_time="10:45",
                ),
                hevy_routine=lift_spec(),
            ),
            dict(
                session_id="nov01-recovery",
                kind="recovery",
                event=dict(
                    summary="PT - Recovery",
                    description="Optional easy walk.",
                    date="2026-11-01",
                    all_day=True,
                    end_date="2026-11-02",
                ),
            ),
        ],
    )
    p.update(changes)
    return p


class FakeDB:
    """Just enough of db.Database for PublicationStore and read_running_workouts."""

    def __init__(self, value):
        self.state = copy.deepcopy(value)
        self.writes = 0

    @contextmanager
    def get_cursor(self):
        db = self

        class Cursor:
            row = None

            def execute(self, sql, args):
                if sql.startswith("UPDATE"):
                    db.state = json.loads(args[0])
                    db.writes += 1
                else:
                    current = db.state.get("current_approved_coaching_week")
                    approval = (db.state.get("approved_coaching_weeks") or {}).get(
                        current
                    )
                    self.row = {
                        "state": copy.deepcopy(db.state),
                        "approval": copy.deepcopy(approval),
                    }

            def fetchone(self):
                return self.row

        yield Cursor()


class Response:
    def __init__(self, status, body):
        self.status_code = status
        self.text = json.dumps(body) if body is not None else ""
        self._body = body

    def json(self):
        return self._body


class FakeHevy:
    """In-memory Hevy REST API. `lose_next_create` simulates an accepted POST whose response is lost."""

    def __init__(self, routines=None):
        self.routines = copy.deepcopy(routines or {})
        self.folders = {11: "Old folder"}
        self.calls = []
        self.lose_next_create = False
        self.on_write = None
        self.mangle = None
        self.counter = 0

    def request(self, method, url, headers=None, json=None, timeout=None):
        assert headers["api-key"] == "test-key" and timeout
        parsed = urlparse(url)
        path = parsed.path.replace("/v1", "", 1)
        query = parse_qs(parsed.query)
        page = int(query.get("page", ["1"])[0])
        size = int(query.get("pageSize", ["10"])[0])
        self.calls.append((method, path))
        if method in ("POST", "PUT") and self.on_write:
            self.on_write(method, path)

        def paged(key, rows):
            return Response(
                200,
                {
                    "page": page,
                    "page_count": max(1, -(-len(rows) // size)),
                    key: rows[(page - 1) * size : page * size],
                },
            )

        if method == "GET" and path == "/exercise_templates":
            return paged("exercise_templates", CATALOG)
        if method == "GET" and path == "/routine_folders":
            return paged(
                "routine_folders",
                [{"id": k, "title": v} for k, v in self.folders.items()],
            )
        if method == "POST" and path == "/routine_folders":
            fid = 100 + len(self.folders)
            self.folders[fid] = json["routine_folder"]["title"]
            return Response(
                201, {"routine_folder": {"id": fid, "title": self.folders[fid]}}
            )
        if method == "GET" and path == "/routines":
            return paged("routines", list(self.routines.values()))
        if method == "POST" and path == "/routines":
            self.counter += 1
            rid = f"new-{self.counter}"
            self.routines[rid] = self.stored(
                rid, json["routine"], json["routine"]["folder_id"]
            )
            if self.lose_next_create:
                self.lose_next_create = False
                return Response(504, {"error": "gateway timeout"})
            return Response(201, {"routine": [self.routines[rid]]})
        rid = path.rsplit("/", 1)[-1]
        if rid not in self.routines:
            return Response(404, {"error": "not found"})
        if method == "PUT":
            assert "folder_id" not in json["routine"]
            self.routines[rid] = self.stored(
                rid,
                json["routine"],
                self.routines[rid]["folder_id"],
                self.routines[rid].get("created_at", "2026-10-01T00:00:00Z"),
            )
            return Response(200, {"routine": [self.routines[rid]]})
        return Response(200, {"routine": self.routines[rid]})

    def stored(self, rid, body, folder_id, created="2026-10-28T12:00:00Z"):
        row = dict(
            id=rid,
            title=body["title"],
            notes=body["notes"],
            folder_id=folder_id,
            created_at=created,
            exercises=[
                dict(title="x", **{k: copy.deepcopy(v) for k, v in e.items()})
                for e in body["exercises"]
            ],
        )
        if self.mangle:
            self.mangle(row)
        return row


def client(fake):
    return HevyClient("test-key", session=fake)


def clock():
    return NOW


class PlanBuildTests(unittest.TestCase):
    def test_new_program_carries_remaining_sessions_and_destination_ids(self):
        manifest, report = build_plan(state(), plan(), "alex", NOW, catalog=CATALOG)
        sessions = {s["session_id"]: s for s in manifest["sessions"]}
        # Oct 27 is past and outside the new window; Oct 29/30 remain and are carried with their event IDs.
        self.assertEqual(
            list(sessions),
            [
                "oct29-lift",
                "oct30-run",
                "oct31-long-run",
                "nov01-recovery",
                "nov01-lift",
            ],
        )
        self.assertEqual(sessions["oct30-run"]["event_id"], "ev-30")
        self.assertTrue(sessions["oct30-run"]["adopt_existing"])
        self.assertNotIn("verified_event_hash", sessions["oct30-run"])
        self.assertEqual(
            sessions["oct31-long-run"]["event"]["start"],
            {"dateTime": "2026-10-31T10:00:00-07:00", "timeZone": Z},
        )
        self.assertEqual(
            sessions["nov01-recovery"]["event"]["transparency"], "transparent"
        )
        self.assertNotIn("hevy_routine", sessions["nov01-lift"])
        self.assertNotIn("watch_run", sessions["oct31-long-run"])
        extra = manifest["publication_plan"]
        self.assertEqual(extra["carried_sessions"], ["oct29-lift", "oct30-run"])
        self.assertEqual(
            extra["hevy"]["routines"]["oct29-lift"],
            {
                "action": "carry",
                "routine_id": "routine-29",
                "spec": dict(
                    captured_at="2026-10-20T00:00:00+00:00",
                    routine_id="routine-29",
                    exercises=[],
                ),
            },
        )
        write = extra["hevy"]["routines"]["nov01-lift"]
        self.assertEqual(write["action"], "write")
        self.assertIsNone(write["prior_routine_id"])
        ex = write["payload"]["exercises"]
        self.assertEqual(
            [e["exercise_template_id"] for e in ex],
            ["T-SLED", "T-BENCH", "T-ROW", "T-LAT", "T-BACK"],
        )
        self.assertEqual([e["superset_id"] for e in ex], [None, 0, 0, 1, 1])
        self.assertEqual(
            ex[1]["sets"][0],
            dict(
                type="normal",
                weight_kg=130 / 2.20462,
                reps=None,
                distance_meters=None,
                duration_seconds=None,
                rep_range={"start": 8, "end": 12},
            ),
        )
        self.assertEqual(
            [s["weight_kg"] for s in ex[3]["sets"]], [10 / 2.20462, 12.5 / 2.20462]
        )
        self.assertIsNone(ex[4]["sets"][0]["weight_kg"])
        self.assertEqual(ex[0]["sets"][0]["duration_seconds"], 60)
        doc = extra["watch"]["document"]
        self.assertEqual(
            (doc["week_start"], doc["week_end"]), ("2026-10-28", "2026-11-01")
        )
        self.assertEqual(
            doc["sessions"],
            {
                "oct30-run": "0699700c-69d2-5daf-933d-388b7d93fa8d",
                "oct31-long-run": watch_run_id("alex", "oct31-long-run"),
            },
        )
        sat = doc["workouts"][1]
        self.assertEqual(sat["scheduled_at"], "2026-10-31T10:00:00-07:00")
        self.assertEqual(sat["title"], "Long run – Sat")
        self.assertEqual(sat["cooldown_seconds"], 360)
        self.assertTrue(all(iv["work_pace_limit"] == PACE for iv in sat["intervals"]))
        self.assertEqual(
            extra["watch"]["origins"],
            {"oct30-run": "carried", "oct31-long-run": "planned"},
        )
        self.assertEqual(
            report["hevy"]["routines"], {"oct29-lift": "carry", "nov01-lift": "create"}
        )
        # The built manifest satisfies stage()'s no-silent-removal and basis checks.
        self.assertEqual(stage(state(), manifest, NOW)[1], "staged")

    def test_all_problems_are_reported_together_before_any_write(self):
        p = plan(destinations=["calendar", "watch"])
        p["sessions"][1]["hevy_routine"]["exercises"][0]["title"] = "Imaginary Press"
        p["sessions"][0]["watch_run"]["intervals"][0]["work_pace_limit"] = dict(
            fastest_seconds_per_mile=900, slowest_seconds_per_mile=600
        )
        p["sessions"].append(
            dict(
                session_id="nov02-run",
                kind="run",
                event=dict(
                    summary="PT - Run",
                    description="Run.",
                    date="2026-11-02",
                    start_time="09:00",
                    end_time="09:30",
                ),
                watch_run=dict(
                    condition="c",
                    intervals=[
                        dict(work_seconds=60, recovery_seconds=60, repetitions=2)
                    ],
                ),
            )
        )
        with self.assertRaises(PlanError) as caught:
            build_plan(state(), p, "alex", NOW, catalog=CATALOG)
        problems = caught.exception.problems
        self.assertIn("hevy_not_requested:nov01-lift", problems)
        self.assertIn("invalid_pace_limit:oct31-long-run", problems)
        self.assertIn("watch_run_outside_program:nov02-run", problems)
        self.assertIn("calendar_manifest:session_outside_program", problems)

    def test_plan_descriptions_are_plain_text_paragraphs(self):
        # real newlines reach the Calendar request unchanged; HTML is refused.
        run = "42 min run/walk.\nFlat loop.\n\nStop for pain.\n\nPlan reference: prog-new."
        lift = "1. Bench 3×8\n2. Row 3×12\n\nElbow ≤1/10.\n\nPlan reference: prog-new."
        p = plan()
        p["sessions"][0]["event"]["description"] = run
        p["sessions"][1]["event"]["description"] = lift
        manifest, _ = build_plan(state(), p, "alex", NOW, catalog=CATALOG)
        by_sid = {s["session_id"]: s for s in manifest["sessions"]}
        self.assertEqual(by_sid["oct31-long-run"]["event"]["description"], run)
        self.assertEqual(by_sid["nov01-lift"]["event"]["description"], lift)
        p["sessions"][1]["event"]["description"] = "<p>1. Bench</p><p>Elbow ≤1/10.</p>"
        with self.assertRaises(PlanError) as caught:
            build_plan(state(), p, "alex", NOW, catalog=CATALOG)
        self.assertIn("calendar_description_html:nov01-lift", caught.exception.problems)

    def test_routine_notes_are_refused_with_a_pointer_to_exercise_notes(self):
        # Hevy saves a routine but drops its routine-level note.
        p = plan()
        p["sessions"][1]["hevy_routine"]["notes"] = "Supersets: A then B."
        with self.assertRaises(PlanError) as caught:
            build_plan(state(), p, "alex", NOW, catalog=CATALOG)
        self.assertEqual(
            caught.exception.problems,
            [
                "hevy_routine_notes_not_kept:nov01-lift: Hevy drops routine-level"
                " notes; put this text in an exercise's notes"
            ],
        )
        p["sessions"][1]["hevy_routine"]["notes"] = "  "
        manifest, _ = build_plan(state(), p, "alex", NOW, catalog=CATALOG)
        payload = manifest["publication_plan"]["hevy"]["routines"]["nov01-lift"][
            "payload"
        ]
        self.assertEqual(payload["notes"], "")
        self.assertEqual(payload["exercises"][0]["notes"], "Warm-up.")

    def test_exercise_titles_must_resolve_in_library_and_hevy_catalog(self):
        p = plan()
        ex = p["sessions"][1]["hevy_routine"]["exercises"]
        ex[0]["title"] = "Imaginary Press"
        ex[2]["template_id"] = (
            "T-BENCH"  # pinned template whose title is a different exercise
        )
        catalog = [t for t in CATALOG if t["id"] != "T-LAT"] + [
            dict(id="T-BACK-2", title="Back Extension (Hyperextension)")
        ]
        with self.assertRaises(PlanError) as caught:
            build_plan(state(), p, "alex", NOW, catalog=catalog)
        problems = " ".join(caught.exception.problems)
        for expected in (
            "not_in_library:nov01-lift#1",
            "hevy_template_title_mismatch:nov01-lift#3",
            "hevy_template_missing:nov01-lift#4",
            "hevy_template_ambiguous:nov01-lift#5",
        ):
            self.assertIn(expected, problems)
        with self.assertRaises(PlanError) as caught:
            build_plan(state(), plan(), "alex", NOW, catalog=None)
        self.assertIn("hevy_template_catalog_required", caught.exception.problems)

    def test_cardio_goes_in_a_routine_with_a_duration(self):
        p = plan()
        p["sessions"][1]["hevy_routine"]["exercises"].insert(
            0, dict(title="Cycling", sets=1, duration_seconds=300, rest_seconds=0)
        )
        catalog = [*CATALOG, dict(id="T-BIKE", title="Cycling")]
        manifest, _ = build_plan(state(), p, "alex", NOW, catalog=catalog)
        bike = manifest["publication_plan"]["hevy"]["routines"]["nov01-lift"][
            "payload"
        ]["exercises"][0]
        self.assertEqual(bike["exercise_template_id"], "T-BIKE")
        self.assertEqual(bike["sets"][0]["duration_seconds"], 300)

    def test_cardio_hevy_lacks_is_reported_as_missing(self):
        p = plan()
        p["sessions"][1]["hevy_routine"]["exercises"][0]["title"] = "Trail Running"
        with self.assertRaises(PlanError) as caught:
            build_plan(state(), p, "alex", NOW, catalog=CATALOG)
        self.assertIn(
            "hevy_template_missing:nov01-lift#1", " ".join(caught.exception.problems)
        )

    def test_invalid_sets_and_rest_are_rejected(self):
        for bad in (
            dict(sets=0, reps=5),
            dict(sets=2, reps=5, rep_range=[5, 8]),
            dict(sets=2),
            dict(sets=2, reps=5, weight_lb=-5),
            dict(sets=2, rep_range=[10, 8]),
        ):
            p = plan()
            ex = p["sessions"][1]["hevy_routine"]["exercises"][1]
            for k in ("sets", "reps", "rep_range", "weight_lb"):
                ex.pop(k, None)
            ex.update(bad)
            with self.assertRaises(PlanError):
                build_plan(state(), p, "alex", NOW, catalog=CATALOG)
        p = plan()
        del p["sessions"][1]["hevy_routine"]["exercises"][1]["rest_seconds"]
        with self.assertRaises(PlanError):
            build_plan(state(), p, "alex", NOW, catalog=CATALOG)

    def test_remaining_session_outside_new_window_needs_reconciliation(self):
        with self.assertRaises(PlanError) as caught:
            build_plan(
                state(), plan(target_start="2026-10-30"), "alex", NOW, catalog=CATALOG
            )
        self.assertIn(
            "remaining_session_outside_program:oct29-lift", caught.exception.problems
        )

    def test_too_many_watch_runs_or_long_window_are_rejected(self):
        p = plan(target_end="2026-11-12")
        with self.assertRaises(PlanError) as caught:
            build_plan(state(), p, "alex", NOW, catalog=CATALOG)
        self.assertIn("watch_window_longer_than_14_days", caught.exception.problems)

    def test_same_program_revision_reuses_routine_and_watch_ids(self):
        s = state()
        old = current_approval(s)
        old["program_id"] = "prog-new"
        p = plan(
            revision=2,
            target_start="2026-10-25",
            target_end="2026-10-31",
            sessions=[
                dict(
                    session_id="oct29-lift",
                    kind="lift",
                    track_completion=True,
                    event=old["plan"]["days"][1]["event"],
                    hevy_routine=lift_spec("Thu • Upper", bench_lb=135),
                ),
                dict(
                    session_id="oct30-run",
                    kind="run",
                    track_completion=True,
                    event=old["plan"]["days"][2]["event"],
                    watch_run=dict(
                        condition="Repeat.",
                        intervals=[
                            dict(work_seconds=300, recovery_seconds=60, repetitions=4)
                        ],
                    ),
                ),
            ],
        )
        manifest, _ = build_plan(s, p, "alex", NOW, catalog=CATALOG)
        sessions = {x["session_id"]: x for x in manifest["sessions"]}
        self.assertEqual(
            list(sessions), ["oct27-run", "oct29-lift", "oct30-run"]
        )  # same program keeps its history
        self.assertEqual(sessions["oct29-lift"]["event_id"], "ev-29")
        extra = manifest["publication_plan"]
        self.assertEqual(
            extra["hevy"]["routines"]["oct29-lift"]["prior_routine_id"], "routine-29"
        )
        self.assertEqual(
            extra["watch"]["document"]["sessions"]["oct30-run"],
            "0699700c-69d2-5daf-933d-388b7d93fa8d",
        )
        self.assertEqual(
            extra["watch"]["document"]["sessions"]["oct27-run"],
            watch_run_id("alex", "oct27-run"),
        )
        self.assertEqual(stage(s, manifest, NOW)[1], "staged")
        p["sessions"][0]["event_id"] = "different"
        with self.assertRaises(PlanError) as caught:
            build_plan(s, p, "alex", NOW, catalog=CATALOG)
        self.assertIn("calendar_binding_changed:oct29-lift", caught.exception.problems)

    def test_republish_keeps_opt_outs_and_tracks_runs_and_lifts_by_default(self):
        s = state()
        old = current_approval(s)
        old["program_id"] = "prog-new"
        days = {d["session_id"]: d for d in old["plan"]["days"]}
        days["oct30-run"]["track_completion"] = False  # deliberately opted out
        del days["oct27-run"]["track_completion"]  # legacy record without flag
        p = plan(
            revision=2,
            target_start="2026-10-25",
            target_end="2026-10-31",
            sessions=[
                dict(
                    session_id="oct30-run",
                    kind="run",
                    event=days["oct30-run"]["event"],
                ),
                dict(
                    session_id="oct31-walk",
                    kind="walk",
                    event=timed("PT - Walk – Sat", "2026-10-31", "09:00", "09:30"),
                ),
            ],
        )
        manifest, report = build_plan(s, p, "alex", NOW, catalog=CATALOG)
        tracked = {x["session_id"]: x["track_completion"] for x in report["sessions"]}
        self.assertEqual(
            tracked,
            {
                "oct27-run": True,  # carried, untracked only by the old default
                "oct29-lift": True,
                "oct30-run": False,  # re-listed without the flag: opt-out kept
                "oct31-walk": False,
            },
        )
        self.assertIn(
            "tracking_opt_out_kept:oct30-run",
            manifest["publication_plan"]["warnings"],
        )
        p["sessions"][0]["track_completion"] = True  # turning it back on is explicit
        manifest, report = build_plan(s, p, "alex", NOW, catalog=CATALOG)
        self.assertTrue(
            next(x for x in report["sessions"] if x["session_id"] == "oct30-run")[
                "track_completion"
            ]
        )
        self.assertNotIn(
            "tracking_opt_out_kept:oct30-run",
            manifest["publication_plan"]["warnings"],
        )

    def test_explicit_null_drops_carried_watch_run_and_rescheduled_run_is_not_carried(
        self,
    ):
        s = state()
        old = current_approval(s)
        old["program_id"] = "prog-new"
        moved = copy.deepcopy(old["plan"]["days"][2]["event"])
        moved["start"]["dateTime"] = "2026-10-31T09:00:00-07:00"
        moved["end"]["dateTime"] = "2026-10-31T09:35:00-07:00"
        p = plan(
            revision=2,
            target_start="2026-10-25",
            target_end="2026-10-31",
            destinations=["calendar"],
            hevy=None,
            watch=None,
            sessions=[
                dict(
                    session_id="oct27-run",
                    kind="run",
                    event=old["plan"]["days"][0]["event"],
                    watch_run=None,
                ),
                dict(
                    session_id="oct30-run",
                    kind="run",
                    track_completion=True,
                    event=moved,
                ),
            ],
        )
        manifest, report = build_plan(s, p, "alex", NOW)
        self.assertIsNone(manifest["publication_plan"]["watch"]["document"])
        self.assertIn(
            "watch_run_not_carried_date_changed:oct30-run", report["warnings"]
        )
        # Calendar-only plans still carry the unchanged Hevy routine ID.
        self.assertEqual(report["hevy"]["routines"], {"oct29-lift": "carry"})


class HevySyncTests(unittest.TestCase):
    def staged(self, value=None, p=None):
        manifest, _ = build_plan(
            value or state(), p or plan(), "alex", NOW, catalog=CATALOG
        )
        db = FakeDB(stage(value or state(), manifest, NOW)[0])
        return db, PublicationStore(db, "alex")

    def test_create_records_intent_before_write_and_retry_is_a_no_op(self):
        db, store = self.staged()
        fake = FakeHevy(
            {"routine-29": dict(id="routine-29", title="Old", folder_id=11)}
        )
        seen = []
        fake.on_write = lambda method, path: seen.append(
            (method, path, copy.deepcopy(db.state[KEY]["pending"].get("hevy")))
        )
        result = sync_hevy(store, client(fake), clock)
        self.assertEqual(result["status"], "verified")
        self.assertEqual(result["routines"]["nov01-lift"]["state"], "verified")
        self.assertEqual(
            result["routines"]["oct29-lift"],
            dict(
                action="carry", state="verified", routine_id="routine-29", problems=[]
            ),
        )
        (m1, p1, h1), (m2, p2, h2) = seen
        self.assertEqual(
            (m1, p1, h1["folder"]["state"]), ("POST", "/routine_folders", "intent")
        )
        self.assertEqual(
            (m2, p2, h2["routines"]["nov01-lift"]["state"]),
            ("POST", "/routines", "intent"),
        )
        self.assertEqual(fake.routines["new-1"]["folder_id"], result["folder_id"])
        writes = [c for c in fake.calls if c[0] != "GET"]
        sync_hevy(store, client(fake), clock)
        self.assertEqual([c for c in fake.calls if c[0] != "GET"], writes)
        self.assertEqual(
            pending_summary(db.state)["hevy"], dict(routines_to_write=1, verified=1)
        )
        self.assertEqual(db.state["unrelated"], {"keep": True})

    def test_lost_create_response_is_adopted_not_duplicated(self):
        db, store = self.staged()
        fake = FakeHevy(
            {"routine-29": dict(id="routine-29", title="Old", folder_id=11)}
        )
        fake.lose_next_create = True
        with self.assertRaises(PublicationError):
            sync_hevy(store, client(fake), clock)
        self.assertEqual(
            db.state[KEY]["pending"]["hevy"]["routines"]["nov01-lift"]["state"],
            "intent",
        )
        result = sync_hevy(store, client(fake), clock)
        self.assertEqual(result["routines"]["nov01-lift"]["routine_id"], "new-1")
        self.assertEqual(sum(1 for c in fake.calls if c == ("POST", "/routines")), 1)
        self.assertIn(("PUT", "/routines/new-1"), fake.calls)
        self.assertEqual(
            sum(1 for c in fake.calls if c == ("POST", "/routine_folders")), 1
        )

    def test_revision_updates_existing_routine_in_place(self):
        s = state()
        current_approval(s)["program_id"] = "prog-new"
        old = current_approval(s)
        p = plan(
            revision=2,
            target_start="2026-10-25",
            target_end="2026-10-31",
            sessions=[
                dict(
                    session_id="oct29-lift",
                    kind="lift",
                    track_completion=True,
                    event=old["plan"]["days"][1]["event"],
                    hevy_routine=lift_spec("Thu • Upper"),
                )
            ],
        )
        db, store = self.staged(s, p)
        fake = FakeHevy(
            {
                "routine-29": dict(
                    id="routine-29", title="Old", notes="", folder_id=11, exercises=[]
                )
            }
        )
        result = sync_hevy(store, client(fake), clock)
        self.assertEqual(result["routines"]["oct29-lift"]["state"], "verified")
        self.assertEqual(
            [c for c in fake.calls if c[0] != "GET"], [("PUT", "/routines/routine-29")]
        )
        self.assertEqual(fake.routines["routine-29"]["title"], "Thu • Upper")

    def test_readback_mismatch_blocks_commit(self):
        db, store = self.staged()
        fake = FakeHevy(
            {"routine-29": dict(id="routine-29", title="Old", folder_id=11)}
        )
        fake.mangle = lambda row: row["exercises"][1]["sets"][0].update(weight_kg=50.0)
        result = sync_hevy(store, client(fake), clock)
        self.assertEqual(result["status"], "incomplete")
        self.assertEqual(
            result["routines"]["nov01-lift"]["problems"], ["exercise2.set1.weight_kg"]
        )
        with self.assertRaises(PublicationError) as caught:
            finalize_plan(db.state, dict(captured_at=NOW.isoformat(), events=[]), NOW)
        self.assertEqual(str(caught.exception), "hevy_routines_not_verified")

    def test_missing_carried_routine_is_reported(self):
        db, store = self.staged()
        fake = FakeHevy()
        result = sync_hevy(store, client(fake), clock)
        self.assertEqual(result["routines"]["oct29-lift"]["state"], "missing")

    def test_readback_comparison_tolerates_rounding_but_not_changes(self):
        payload = dict(
            title="T",
            notes="",
            exercises=[
                dict(
                    exercise_template_id="A",
                    superset_id=None,
                    rest_seconds=60,
                    notes="",
                    sets=[
                        dict(
                            type="normal",
                            weight_kg=58.97,
                            reps=None,
                            duration_seconds=None,
                            distance_meters=None,
                            rep_range={"start": 8, "end": 12},
                        )
                    ],
                )
            ],
        )
        readback = copy.deepcopy(payload)
        readback["notes"] = None
        readback["exercises"][0]["sets"][0].update(weight_kg=59.0, reps=None, index=0)
        self.assertEqual(routine_mismatches(payload, readback), [])
        # a routine-level note Hevy didn't keep is not a mismatch; exercise notes are.
        self.assertEqual(
            routine_mismatches({**payload, "notes": "Supersets."}, readback), []
        )
        del readback["notes"]
        self.assertEqual(routine_mismatches(payload, readback), [])
        readback["exercises"][0]["notes"] = "Changed."
        self.assertEqual(routine_mismatches(payload, readback), ["exercise1.notes"])
        readback["exercises"][0]["notes"] = ""
        readback["exercises"][0]["sets"][0]["rep_range"] = {"start": 8, "end": 10}
        readback["exercises"][0]["rest_seconds"] = 90
        self.assertEqual(
            routine_mismatches(payload, readback),
            ["exercise1.rest_seconds", "exercise1.set1.rep_range"],
        )


def hevy_shown_lb(kg):
    """What Hevy shows in pounds for a stored kg weight: kg x 2.20462, to the hundredth."""
    return round(kg * 2.20462, 2)


def one_set_payload(kg):
    return dict(
        title="T",
        notes="",
        exercises=[
            dict(
                exercise_template_id="A",
                superset_id=None,
                rest_seconds=60,
                notes="",
                sets=[dict(type="normal", weight_kg=kg, reps=8)],
            )
        ],
    )


class HevyPoundWeightTests(unittest.TestCase):
    """the plan's pounds reach Hevy so that Hevy shows the same pounds."""

    # Common dumbbell and plate weights: 2.5 to 100 lb in 2.5 lb steps (covers 5 lb steps).
    POUNDS = [n * 2.5 for n in range(1, 41)]

    def test_common_weights_show_the_prescribed_pounds(self):
        for lb in self.POUNDS:
            with self.subTest(lb=lb):
                kg = hevy_weight_kg(lb)
                self.assertEqual(hevy_shown_lb(kg), lb)
                # A display that cuts off rather than rounds shows the same pounds too.
                self.assertEqual(int(kg * 2.20462 * 100 + 1e-6) / 100, lb)

    def test_matches_what_hevy_stores_when_pounds_are_typed_in_the_app(self):
        # Read back from the athlete's Hevy routines on Dec 11 (sets entered in the app).
        stored = {
            5: 2.267964547178199,
            10: 4.535929094356398,
            12.5: 5.669911367945497,
            15: 6.8038936415345965,
            45: 20.41168092460379,
            100: 45.35929094356398,
        }
        for lb, kg in stored.items():
            self.assertEqual(hevy_weight_kg(lb), kg)

    def test_two_decimal_kg_was_the_bug(self):
        self.assertEqual(hevy_shown_lb(round(15 * 0.45359237, 2)), 14.99)
        self.assertEqual(hevy_shown_lb(hevy_weight_kg(15)), 15)

    def test_planned_sets_carry_the_unrounded_weight(self):
        problems = []
        sets = hevy_sets(
            dict(sets=[dict(reps=10, weight_lb=15), dict(reps=10, weight_lb=0)]),
            "x",
            problems,
        )
        self.assertEqual(problems, [])
        self.assertEqual(sets[0]["weight_kg"], 15 / 2.20462)
        self.assertIsNone(sets[1]["weight_kg"])

    def test_readback_tolerates_hevy_rounding_and_old_two_decimal_routines(self):
        exact = hevy_weight_kg(15)
        # A weight Hevy keeps as sent, or rounds to the hundredth of a kg, passes.
        self.assertEqual(
            routine_mismatches(one_set_payload(exact), one_set_payload(exact)), []
        )
        self.assertEqual(
            routine_mismatches(one_set_payload(exact), one_set_payload(6.8)), []
        )
        # A legacy routine published with two-decimal kg still verifies against itself.
        self.assertEqual(
            routine_mismatches(one_set_payload(6.8), one_set_payload(6.8)), []
        )
        # A real change is still caught.
        self.assertEqual(
            routine_mismatches(
                one_set_payload(exact), one_set_payload(hevy_weight_kg(17.5))
            ),
            ["exercise1.set1.weight_kg"],
        )


class CommitTests(unittest.TestCase):
    def test_commit_attaches_watch_and_hevy_ids_with_one_receipt(self):
        manifest, _ = build_plan(state(), plan(), "alex", NOW, catalog=CATALOG)
        db = FakeDB(stage(state(), manifest, NOW)[0])
        store = PublicationStore(db, "alex")
        sync_hevy(
            store,
            client(
                FakeHevy(
                    {"routine-29": dict(id="routine-29", title="Old", folder_id=11)}
                )
            ),
            clock,
        )
        empty = dict(captured_at=NOW.isoformat(), events=[])
        rows = []
        for s in manifest["sessions"]:
            if s.get("event_id"):
                rows.append(
                    {
                        **copy.deepcopy(s["event"]),
                        "id": s["event_id"],
                        "status": "confirmed",
                    }
                )
                continue
            action = store.mutate(
                lambda st, s=s: claim(st, s["session_id"], empty, NOW)
            )
            self.assertEqual(action["action"], "create")
            self.assertEqual(action["request"]["attendees"], [])
            rows.append(
                {
                    **copy.deepcopy(s["event"]),
                    "id": "created-" + s["session_id"],
                    "status": "confirmed",
                }
            )
        snapshot = dict(captured_at=NOW.isoformat(), events=rows)
        with self.assertRaises(
            PublicationError
        ):  # an unwritten Hevy routine blocks activation
            fresh = FakeDB(stage(state(), manifest, NOW)[0])
            finalize_plan(fresh.state, snapshot, NOW)
        approval = store.mutate(lambda st: finalize_plan(st, snapshot, NOW))
        impl = approval["implementation_state"]
        self.assertEqual(
            impl["hevy_routines"]["routines"],
            {"oct29-lift": "routine-29", "nov01-lift": "new-1"},
        )
        self.assertEqual(impl["hevy_routines"]["prior_folder_id"], 11)
        snap29 = dict(
            captured_at="2026-10-20T00:00:00+00:00",
            routine_id="routine-29",
            exercises=[],
        )
        spec = impl["hevy_routines"]["routine_specs"]["nov01-lift"]
        self.assertEqual(
            (spec["routine_id"], spec["captured_at"]), ("new-1", NOW.isoformat())
        )
        payload = manifest["publication_plan"]["hevy"]["routines"]["nov01-lift"][
            "payload"
        ]
        self.assertEqual(spec["title"], payload["title"])
        bench = spec["exercises"][1]
        self.assertEqual(
            (
                bench["exercise_template_id"],
                bench["title"],
                bench["superset_id"],
                bench["rest_seconds"],
            ),
            ("T-BENCH", "x", 0, 60),
        )
        self.assertEqual(
            bench["sets"][0],
            dict(
                type="normal",
                weight_kg=130 / 2.20462,
                reps=None,
                rep_range={"start": 8, "end": 12},
                duration_seconds=None,
                distance_meters=None,
            ),
        )
        self.assertEqual(
            impl["hevy_routines"]["routine_specs"]["oct29-lift"], snap29
        )  # carried unchanged
        doc = impl["watch_running_workouts"]
        self.assertEqual(doc["approval_id"], approval["approval_id"])
        served = read_running_workouts(db, "alex")
        self.assertEqual(
            [w["id"] for w in served["workouts"]], list(doc["sessions"].values())
        )
        receipt = publication_receipt(current_approval(db.state))
        self.assertEqual(receipt["destinations"], ["calendar", "hevy", "watch"])
        self.assertEqual(receipt["hevy"]["routines"]["nov01-lift"]["origin"], "created")
        self.assertEqual(receipt["hevy"]["routines"]["oct29-lift"]["origin"], "carried")
        self.assertEqual(
            {w["session_id"]: w["origin"] for w in receipt["watch"]["workouts"]},
            {"oct30-run": "carried", "oct31-long-run": "planned"},
        )
        self.assertEqual(receipt["carried_sessions"], ["oct29-lift", "oct30-run"])
        self.assertEqual(len(receipt["calendar"]["sessions"]), 5)
        self.assertIsNone(db.state[KEY]["pending"])
        # A repeated commit with a fresh matching readback is a no-op.
        before = copy.deepcopy(db.state)
        store.mutate(lambda st: finalize_plan(st, snapshot, NOW))
        self.assertEqual(db.state, before)


class AbandonTests(unittest.TestCase):
    """a staged save that was never committed can be set aside and restaged."""

    def stuck(self):
        s = state()
        current_approval(s)["publication_fingerprint"] = "old-fp"
        s[KEY] = dict(
            last_published=dict(
                approval_id="old-approval",
                fingerprint="old-fp",
                published_at="2026-10-20T00:00:00+00:00",
            )
        )
        manifest, _ = build_plan(s, plan(), "alex", NOW, catalog=CATALOG)
        db = FakeDB(stage(s, manifest, NOW)[0])
        store = PublicationStore(db, "alex")
        # Hevy creates the routine but reads it back differently: the save is stuck.
        fake = FakeHevy(
            {"routine-29": dict(id="routine-29", title="Old", folder_id=11)}
        )
        fake.mangle = lambda row: row["exercises"][1]["sets"][0].update(weight_kg=50.0)
        self.assertEqual(sync_hevy(store, client(fake), clock)["status"], "incomplete")
        # Calendar: the new recovery event was already created and verified.
        empty = dict(captured_at=NOW.isoformat(), events=[])
        store.mutate(lambda st: claim(st, "nov01-recovery", empty, NOW))
        rec = next(
            x for x in manifest["sessions"] if x["session_id"] == "nov01-recovery"
        )
        created = {
            **copy.deepcopy(rec["event"]),
            "id": "created-rec",
            "status": "confirmed",
        }
        store.mutate(
            lambda st: verify(
                st, dict(captured_at=NOW.isoformat(), events=[created]), NOW
            )
        )
        return db, store, fake, created

    def corrected_plan(self):
        p = plan()
        p["sessions"][1]["hevy_routine"] = lift_spec(bench_lb=110)
        p["sessions"][2]["event"]["description"] = "Optional easy walk, 20 min."
        return p

    def test_abandon_keeps_a_record_and_a_restage_reuses_what_was_written(self):
        db, store, fake, created = self.stuck()
        active, published = (
            copy.deepcopy(current_approval(db.state)),
            copy.deepcopy(db.state[KEY]["last_published"]),
        )
        fixed = self.corrected_plan()
        other, _ = build_plan(db.state, fixed, "alex", NOW, catalog=CATALOG)
        with self.assertRaises(PublicationError) as caught:
            stage(db.state, other, NOW)
        self.assertEqual(str(caught.exception), "another_publication_pending")
        stuck = copy.deepcopy(db.state[KEY]["pending"])

        record = store.mutate(
            lambda st: abandon(st, "Hevy reads the bench back at 50 kg", NOW)
        )
        self.assertIsNone(db.state[KEY]["pending"])
        self.assertEqual(current_approval(db.state), active)
        self.assertEqual(db.state[KEY]["last_published"], published)
        self.assertEqual(db.state["unrelated"], {"keep": True})
        kept = db.state[KEY]["abandoned"]
        self.assertEqual(len(kept), 1)
        self.assertEqual(kept[0]["pending"], stuck)
        self.assertEqual(
            (record["reason"], record["fingerprint"], record["active_approval_id"]),
            (
                "Hevy reads the bench back at 50 kg",
                stuck["fingerprint"],
                "old-approval",
            ),
        )
        self.assertEqual(
            record["written"]["hevy"],
            [
                dict(
                    session_id="nov01-lift",
                    action="create",
                    state="mismatch",
                    routine_id="new-1",
                    intent_at=NOW.isoformat(),
                )
            ],
        )
        self.assertEqual(
            [r for r in record["written"]["calendar"] if r["state"] == "verified"],
            [
                dict(
                    session_id="nov01-recovery",
                    state="verified",
                    calendar_id="primary",
                    event_id="created-rec",
                    event_hash=stuck["receipts"]["nov01-recovery"]["event_hash"],
                )
            ],
        )

        # Restage: the routine and event the abandoned save created are updated, not duplicated.
        manifest, report = build_plan(db.state, fixed, "alex", NOW, catalog=CATALOG)
        self.assertIn("reusing_abandoned_hevy_routine:nov01-lift", report["warnings"])
        self.assertIn(
            "reusing_abandoned_calendar_event:nov01-recovery", report["warnings"]
        )
        self.assertEqual(report["hevy"]["routines"]["nov01-lift"], "update")
        abandoned_folder = record["written"]["hevy_folder"]
        self.assertEqual(
            abandoned_folder,
            dict(
                folder_id=fake.routines["new-1"]["folder_id"],
                title=fixed["hevy"]["folder_title"],
            ),
        )
        self.assertNotEqual(abandoned_folder["folder_id"], 11)
        self.assertEqual(
            manifest["publication_plan"]["hevy"]["folder_id"],
            abandoned_folder["folder_id"],
        )
        rec = next(
            x for x in manifest["sessions"] if x["session_id"] == "nov01-recovery"
        )
        self.assertEqual(
            (rec["event_id"], rec["adopt_existing"]), ("created-rec", True)
        )
        self.assertEqual(store.mutate(lambda st: stage(st, manifest, NOW)), "staged")
        fake.mangle = None
        result = sync_hevy(store, client(fake), clock)
        self.assertEqual(result["status"], "verified")
        self.assertEqual(result["routines"]["nov01-lift"]["routine_id"], "new-1")
        self.assertEqual(sum(1 for c in fake.calls if c == ("POST", "/routines")), 1)
        self.assertIn(("PUT", "/routines/new-1"), fake.calls)
        self.assertEqual(result["folder_id"], abandoned_folder["folder_id"])
        actions = {
            a["session_id"]: a
            for a in preview(
                db.state,
                manifest,
                dict(captured_at=NOW.isoformat(), events=[created]),
                NOW,
            )
        }
        self.assertEqual(actions["nov01-recovery"]["action"], "update")
        self.assertEqual(
            actions["nov01-recovery"]["request"]["event_id"], "created-rec"
        )

    def test_a_save_staged_on_another_program_does_not_reuse_abandoned_ids(self):
        db, store, _, _ = self.stuck()
        store.mutate(lambda st: abandon(st, "replanning", NOW))
        _, report = build_plan(
            db.state,
            plan(program_id="prog-other"),
            "alex",
            NOW,
            catalog=CATALOG,
        )
        self.assertEqual(report["hevy"]["routines"]["nov01-lift"], "create")
        self.assertFalse([w for w in report["warnings"] if "abandoned" in w])

    def test_abandon_refuses_without_a_save_a_reason_or_once_committed(self):
        with self.assertRaises(PublicationError) as caught:
            abandon(state(), "nothing staged", NOW)
        self.assertEqual(str(caught.exception), "no_pending_publication")
        db, _, _, _ = self.stuck()
        with self.assertRaises(PublicationError) as caught:
            abandon(db.state, "  ", NOW)
        self.assertEqual(str(caught.exception), "abandon_reason_required")
        fingerprint = db.state[KEY]["pending"]["fingerprint"]
        for committed in (
            lambda st: st[KEY]["last_published"].update(fingerprint=fingerprint),
            lambda st: current_approval(st).update(publication_fingerprint=fingerprint),
        ):
            s = copy.deepcopy(db.state)
            committed(s)
            with self.assertRaises(PublicationError) as caught:
                abandon(s, "too late", NOW)
            self.assertEqual(
                str(caught.exception), "pending_publication_already_committed"
            )

    def test_cli_abandon_needs_a_reason_and_reports_the_active_program(self):
        from trainer.commands.publish_training import parser, run

        db, store, _, _ = self.stuck()
        with self.assertRaises(SystemExit), redirect_stderr(io.StringIO()):
            parser().parse_args(["abandon"])
        args = parser().parse_args(["abandon", "--reason", "routine note mismatch"])
        result = run(args, db, store, NOW)
        self.assertEqual(result["status"], "abandoned")
        self.assertEqual(result["active_approval_id"], "old-approval")
        self.assertEqual(result["abandoned"]["reason"], "routine note mismatch")
        self.assertNotIn("pending", result["abandoned"])


class FakeCalendar:
    """Calendar events by (calendar_id, id); a snapshot holds only what calendar_reads asks for."""

    def __init__(self, *rows):
        self.rows = {}
        for r in rows:
            self.add(r)

    def add(self, row):
        self.rows[(row.get("calendar_id", "primary"), row["id"])] = row

    @staticmethod
    def span(row):
        def moment(boundary):
            kind, value = boundary
            if kind == "time":
                return datetime.fromisoformat(value)
            return datetime.fromisoformat(value + "T00:00:00").replace(
                tzinfo=ZoneInfo(Z)
            )

        e = canonical_event(row)
        return moment(e["start"]), moment(e["end"])

    def snapshot(self, reads):
        events = []
        for r in reads:
            if "event_id" in r:
                found = [self.rows.get((r["calendar_id"], r["event_id"]))]
            else:
                low = datetime.fromisoformat(r["search"]["time_min"])
                high = datetime.fromisoformat(r["search"]["time_max"])
                found = [
                    row
                    for (cal, _), row in self.rows.items()
                    if cal == r["calendar_id"]
                    and self.span(row)[0] < high
                    and self.span(row)[1] > low
                ]
            events += [copy.deepcopy(x) for x in found if x and x not in events]
        return dict(captured_at=NOW.isoformat(), events=events)


class CalendarReadsTests(unittest.TestCase):
    """status lists the Calendar events each step compares, and the next command."""

    def setUp(self):
        self.state = state()
        days = current_approval(self.state)["plan"]["days"]
        for d in days:
            d["verified_event_hash"] = event_hash(d["event"])
        self.calendar = FakeCalendar(
            *[
                {
                    **copy.deepcopy(d["event"]),
                    "id": d["event_id"],
                    "status": "confirmed",
                }
                for d in days
            ],
            # the athlete's own events: one inside a new session's window, one outside it.
            {
                **timed("Dentist", "2026-10-31", "10:15", "11:00"),
                "id": "own-1",
                "status": "confirmed",
            },
            {
                **timed("Dinner", "2026-10-31", "19:00", "21:00"),
                "id": "own-2",
                "status": "confirmed",
            },
        )
        p = plan()
        # An update: the Oct 30 run keeps its session_id and event, with a new prescription.
        p["sessions"].append(
            dict(
                session_id="oct30-run",
                kind="run",
                event=dict(
                    summary="PT - Run – Fri",
                    description="Easier: 25 min run/walk. Stop for pain.",
                    date="2026-10-30",
                    start_time="17:45",
                    end_time="18:20",
                ),
            )
        )
        self.plan = p
        self.manifest, _ = build_plan(self.state, p, "alex", NOW, catalog=CATALOG)

    def status(self, db):
        from trainer.commands.publish_training import parser, run

        return run(
            parser().parse_args(["status"]), db, PublicationStore(db, "alex"), NOW
        )

    def test_plan_reads_before_staging_match_preview(self):
        reads = calendar_reads(self.state, self.manifest["sessions"])
        by_sid = {r["session_id"]: r for r in reads}
        self.assertEqual(
            [r["session_id"] for r in reads],
            [s["session_id"] for s in self.manifest["sessions"]],
        )
        self.assertEqual(by_sid["oct29-lift"]["event_id"], "ev-29")  # carried
        self.assertEqual(by_sid["oct30-run"]["event_id"], "ev-30")  # update
        self.assertNotIn("event_id", by_sid["oct31-long-run"])  # create
        actions = {
            a["session_id"]: a["action"]
            for a in preview(
                self.state, self.manifest, self.calendar.snapshot(reads), NOW
            )
        }
        self.assertEqual(
            actions,
            {
                "oct29-lift": "verify",
                "oct30-run": "update",
                "oct31-long-run": "create",
                "nov01-lift": "create",
                "nov01-recovery": "create",
            },
        )

    def test_pending_save_lists_events_and_windows_through_to_commit(self):
        db = FakeDB(stage(self.state, self.manifest, NOW)[0])
        store = PublicationStore(db, "alex")
        result = self.status(db)
        reads = result["calendar_reads"]
        self.assertEqual((reads["source"], reads["max_age_seconds"]), ("pending", 300))
        by_sid = {r["session_id"]: r for r in reads["sessions"]}
        self.assertEqual(
            by_sid["oct30-run"],
            dict(
                session_id="oct30-run",
                calendar_id="primary",
                title="PT - Run – Fri",
                state=None,
                event_id="ev-30",
            ),
        )
        self.assertEqual(by_sid["oct29-lift"]["event_id"], "ev-29")
        self.assertEqual(
            by_sid["oct31-long-run"]["search"],
            dict(
                time_min="2026-10-31T17:00:00+00:00",
                time_max="2026-10-31T17:45:00+00:00",
            ),
        )
        # All-day: local midnights, across the Nov 1 change from daylight time.
        self.assertEqual(
            by_sid["nov01-recovery"]["search"],
            dict(
                time_min="2026-11-01T00:00:00-07:00",
                time_max="2026-11-02T00:00:00-08:00",
            ),
        )
        self.assertEqual(result["next"]["command"], "hevy")

        sync_hevy(
            store,
            client(
                FakeHevy(
                    {"routine-29": dict(id="routine-29", title="Old", folder_id=11)}
                )
            ),
            clock,
        )
        self.assertEqual(
            self.status(db)["next"]["command"],
            "preview --plan PLAN --snapshot SNAPSHOT",
        )
        # Claim and write each create/update, each from a snapshot of exactly the listed reads.
        for sid in ("oct30-run", "oct31-long-run", "nov01-lift", "nov01-recovery"):
            snap = self.calendar.snapshot(self.status(db)["calendar_reads"]["sessions"])
            action = store.mutate(
                lambda st, sid=sid, snap=snap: claim(st, sid, snap, NOW)
            )
            req = action["request"]
            row = next(s for s in self.manifest["sessions"] if s["session_id"] == sid)
            written = {
                **copy.deepcopy(row["event"]),
                "id": req.get("event_id") or "created-" + sid,
                "status": "confirmed",
            }
            self.calendar.add(written)
        result = self.status(db)
        self.assertEqual(result["next"]["command"], "verify --snapshot SNAPSHOT")
        self.assertEqual(
            {r["session_id"]: r["state"] for r in result["calendar_reads"]["sessions"]},
            {
                "oct29-lift": None,
                "oct30-run": "claimed",
                "oct31-long-run": "claimed",
                "nov01-lift": "claimed",
                "nov01-recovery": "claimed",
            },
        )
        snap = self.calendar.snapshot(result["calendar_reads"]["sessions"])
        self.assertIn(
            "own-1", [e["id"] for e in snap["events"]]
        )  # in a window, not bound
        self.assertNotIn("own-2", [e["id"] for e in snap["events"]])
        self.assertEqual(store.mutate(lambda st: verify(st, snap, NOW)), [])
        result = self.status(db)
        self.assertEqual(result["next"]["command"], "commit --snapshot SNAPSHOT")
        # Verified creates are now listed by their event ID.
        self.assertEqual(
            {
                r["session_id"]: r.get("event_id")
                for r in result["calendar_reads"]["sessions"]
            },
            {
                "oct29-lift": "ev-29",
                "oct30-run": "ev-30",
                "oct31-long-run": "created-oct31-long-run",
                "nov01-lift": "created-nov01-lift",
                "nov01-recovery": "created-nov01-recovery",
            },
        )
        snap = self.calendar.snapshot(result["calendar_reads"]["sessions"])
        store.mutate(lambda st: finalize_plan(st, snap, NOW))

        # Nothing pending: the active program's events, and check next.
        result = self.status(db)
        self.assertIsNone(result["pending"])
        self.assertEqual(result["calendar_reads"]["source"], "active")
        self.assertEqual(result["next"]["command"], "check --snapshot SNAPSHOT")
        reads = result["calendar_reads"]["sessions"]
        self.assertTrue(all("event_id" in r and r["state"] is None for r in reads))
        days = current_approval(db.state)["plan"]["days"]
        actions = preview(
            db.state, {"sessions": days}, self.calendar.snapshot(reads), NOW
        )
        self.assertEqual({a["action"] for a in actions}, {"verify"})

    def test_lost_create_response_is_found_in_its_window(self):
        db = FakeDB(stage(self.state, self.manifest, NOW)[0])
        store = PublicationStore(db, "alex")
        reads = self.status(db)["calendar_reads"]["sessions"]
        store.mutate(
            lambda st: claim(st, "nov01-recovery", self.calendar.snapshot(reads), NOW)
        )
        rec = next(
            s for s in self.manifest["sessions"] if s["session_id"] == "nov01-recovery"
        )
        # The create went through but its ID was never seen.
        self.calendar.add(
            {**copy.deepcopy(rec["event"]), "id": "lost-id", "status": "confirmed"}
        )
        reads = self.status(db)["calendar_reads"]["sessions"]
        entry = next(r for r in reads if r["session_id"] == "nov01-recovery")
        self.assertEqual(entry["state"], "claimed")
        self.assertIn("search", entry)
        store.mutate(lambda st: verify(st, self.calendar.snapshot(reads), NOW))
        receipt = db.state[KEY]["pending"]["receipts"]["nov01-recovery"]
        self.assertEqual(
            (receipt["state"], receipt["event_id"]), ("verified", "lost-id")
        )

    def test_nothing_pending_with_older_format_days(self):
        s = state()
        current_approval(s)["plan"]["days"].append(dict(date="2026-10-31"))
        result = publication_status(s)
        self.assertEqual(result["calendar_reads"]["source"], "active")
        self.assertEqual(
            [r["session_id"] for r in result["calendar_reads"]["sessions"]],
            ["oct27-run", "oct29-lift", "oct30-run"],
        )
        self.assertEqual(result["next"]["command"], "check --snapshot SNAPSHOT")
        current_approval(s)["plan"]["days"] = [dict(date="2026-10-31")]
        result = publication_status(s)
        self.assertEqual(
            result["calendar_reads"],
            dict(source=None, max_age_seconds=300, sessions=[]),
        )
        self.assertEqual(result["next"]["command"], "validate --plan PLAN")

    def test_nothing_pending_and_no_program(self):
        s = state()
        s.pop("current_approved_coaching_week")
        result = publication_status(s)
        self.assertEqual(
            result["calendar_reads"],
            dict(source=None, max_age_seconds=300, sessions=[]),
        )
        self.assertEqual(result["next"]["command"], "validate --plan PLAN")


class HevyClientTests(unittest.TestCase):
    def test_paginates_and_keeps_key_out_of_errors(self):
        fake = FakeHevy()
        c = client(fake)
        self.assertEqual(len(c.templates()), len(CATALOG))
        fake.routines = {f"r{i}": dict(id=f"r{i}", title=str(i)) for i in range(23)}
        self.assertEqual(len(c.routines()), 23)
        with self.assertRaises(PublicationError) as caught:
            c.routine("nope")
        self.assertIn("404", str(caught.exception))
        self.assertNotIn("test-key", str(caught.exception))
        with self.assertRaises(PublicationError):
            HevyClient("")


if __name__ == "__main__":
    unittest.main()
