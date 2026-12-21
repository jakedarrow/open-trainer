import copy
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from trainer.coaching_publication import (
    PublicationError,
    canonical_event,
    connector_request,
    completion_tracked,
    current_approval,
    event_hash,
    keep_opt_outs,
    validate_manifest,
    stage,
    preview,
    claim,
    verify,
    finalize,
    pending_summary,
)

NOW = datetime(2026, 10, 28, 12, tzinfo=timezone.utc)
MACRO = dict(plan_id="test-plan", revision=1, block_id="base")


def state():
    return dict(
        athlete_goals_v1={
            "macrocycle_plan": dict(
                plan_id="test-plan", revision=1, current_block_id="base"
            ),
            "daily_steps": {"keep": True},
        },
        approved_coaching_weeks={
            "old": {
                "approval_id": "old-approval",
                "status": "approved",
                "plan": {"days": []},
            }
        },
        current_approved_coaching_week="old",
        unrelated={"keep": True},
    )


def raw_manifest(sessions):
    return dict(
        version=1,
        athlete_id="test-athlete",
        program_id="program",
        revision=1,
        title="Test program",
        target_start="2026-10-26",
        target_end="2026-11-08",
        source_macrocycle=MACRO,
        source_approval_id="old-approval",
        approval_source="Explicit test approval",
        sessions=sessions,
    )


def session(sid, kind, day="2026-10-29", **extra):
    z = "America/Los_Angeles"
    return dict(
        session_id=sid,
        kind=kind,
        zone=z,
        calendar_id="primary",
        event=dict(
            summary=f"PT - {kind}",
            description="Prescription. Stop for pain.",
            start={"dateTime": f"{day}T17:30:00-07:00", "timeZone": z},
            end={"dateTime": f"{day}T18:15:00-07:00", "timeZone": z},
            visibility="private",
            transparency="opaque",
        ),
        **extra,
    )


def manifest(bound=True):
    event = dict(
        summary="Easy walk",
        description="Easy 15 minutes. Stop for pain.",
        start={
            "dateTime": "2026-10-29T17:30:00-07:00",
            "timeZone": "America/Los_Angeles",
        },
        end={
            "dateTime": "2026-10-29T17:45:00-07:00",
            "timeZone": "America/Los_Angeles",
        },
        visibility="private",
        transparency="opaque",
    )
    return validate_manifest(
        dict(
            version=1,
            athlete_id="test-athlete",
            program_id="program",
            revision=1,
            title="Test program",
            target_start="2026-10-26",
            target_end="2026-11-08",
            source_macrocycle=MACRO,
            source_approval_id="old-approval",
            approval_source="Explicit test approval",
            sessions=[
                dict(
                    session_id="walk",
                    kind="walk",
                    zone="America/Los_Angeles",
                    calendar_id="primary",
                    event_id="event-1" if bound else None,
                    adopt_existing=bound,
                    event=event,
                )
            ],
        ),
        "test-athlete",
    )


def row(m, identity="event-1"):
    return {
        **copy.deepcopy(m["sessions"][0]["event"]),
        "id": identity,
        "status": "confirmed",
    }


def snap(*events, now=NOW):
    return dict(captured_at=now.isoformat(), events=list(events))


# event_hash() of the walk event with description
# "<p>Easy 15 minutes.</p><p>Stop for pain.</p>", computed by legacy HTML formatter.
LEGACY_HASH = "1a882fe8049c3ffe189bc785a98445822522d71cdc3a7edcfbcc32569774c283"
LIFT = (
    'Hevy routine: "Sun Nov 29 • Legs B + Chest" (~45–50 min, supersets loaded).\n'
    "\n"
    "1. Sled push/pull 3 rounds (warm-up, 4–5/10)\n"
    "2. Barbell RDL 3×8 @95 lb ↔ dumbbell lateral raise 3×12–20 @10 lb\n"
    "3. Incline bench 3×8–12 @115 lb ↔ seated cable row 3×12 @100 lb\n"
    "\n"
    "Lateral raise: lead with the elbows, stop at shoulder height.\n"
    "RDL: hinge at the hips with the spine held still.\n"
    "\n"
    "Plan reference: alex-2026-11-25-rebuild-week-1. Scheduled effort, not a completed workout."
)
RUN = (
    "35 min: walk 5 min → 4 × (4 min easy jog / 1 min walk) → walk 6 min.\n"
    "Flat familiar loop. Easy = full-sentence pace.\n"
    "\n"
    "Stop jogging for joint pain, ordinary-range tingling or altered stride.\n"
    "\n"
    "Plan reference: alex-2026-11-25-rebuild-week-1. Scheduled effort, not a completed workout."
)


def published():
    m = manifest()
    s, _ = stage(state(), m, NOW)
    return finalize(s, snap(row(m)), NOW)[0]


class PublicationTests(unittest.TestCase):
    def test_validation_rejects_missing_approval_scope_and_duplicate_binding(self):
        for mutate in (
            lambda m: m.update(approval_source=""),
            lambda m: m.update(athlete_id="other"),
            lambda m: m["sessions"].append(copy.deepcopy(m["sessions"][0])),
        ):
            m = manifest()
            mutate(m)
            with self.assertRaises(PublicationError):
                validate_manifest(m, "test-athlete")

    def test_stage_and_preview_do_not_activate_or_mutate_input(self):
        initial = state()
        before = copy.deepcopy(initial)
        m = manifest()
        s, result = stage(initial, m, NOW)
        self.assertEqual(initial, before)
        self.assertEqual(result, "staged")
        self.assertEqual(current_approval(s)["approval_id"], "old-approval")
        self.assertEqual(preview(s, m, snap(row(m)), NOW)[0]["action"], "verify")
        resumed, result = stage(s, m, NOW)
        self.assertEqual(resumed, s)
        self.assertEqual(result, "resumed")

    def test_commit_adopts_existing_event_and_preserves_unrelated_state(self):
        m = manifest()
        s, _ = stage(state(), m, NOW)
        s, approval = finalize(s, snap(row(m)), NOW)
        self.assertEqual(current_approval(s)["approval_id"], approval["approval_id"])
        self.assertEqual(approval["plan"]["days"][0]["event_id"], "event-1")
        self.assertEqual(s["unrelated"], {"keep": True})
        self.assertEqual(s["athlete_goals_v1"], state()["athlete_goals_v1"])
        self.assertIn("old", s["approved_coaching_weeks"])
        scheduled = approval["implementation_state"]["publication_receipt"]["schedule"][
            0
        ]
        self.assertEqual(scheduled["kind"], "walk")
        self.assertFalse(scheduled["track_completion"])
        self.assertTrue(scheduled["end"].endswith("-07:00"))
        self.assertIsNone(pending_summary(s))
        again, approval2 = finalize(s, snap(row(m)), NOW)
        self.assertEqual(s, again)
        self.assertEqual(approval, approval2)
        self.assertEqual(stage(s, m, NOW)[1], "already_published")

    def test_stale_snapshot_or_drift_never_commits(self):
        m = manifest()
        s, _ = stage(state(), m, NOW)
        with self.assertRaises(PublicationError):
            finalize(s, snap(row(m), now=NOW - timedelta(minutes=6)), NOW)
        changed = row(m)
        changed["description"] = "Changed externally"
        self.assertEqual(preview(s, m, snap(changed), NOW)[0]["action"], "conflict")
        with self.assertRaises(PublicationError):
            finalize(s, snap(changed), NOW)
        self.assertEqual(current_approval(s)["approval_id"], "old-approval")

    def test_new_past_session_cannot_create_fictional_history(self):
        m = manifest(bound=False)
        m["sessions"][0]["event"]["start"]["dateTime"] = "2026-10-27T17:30:00-07:00"
        m["sessions"][0]["event"]["end"]["dateTime"] = "2026-10-27T17:45:00-07:00"
        self.assertEqual(
            preview(state(), m, snap(), NOW)[0]["action"], "past_session_conflict"
        )

    def test_partial_receipts_are_visible_without_activating_plan(self):
        m = manifest()
        another = copy.deepcopy(m["sessions"][0])
        another.update(session_id="second", event_id="event-2")
        m["sessions"].append(another)
        s, _ = stage(state(), m, NOW)
        s, problems = verify(s, snap(row(m)), NOW)
        self.assertEqual(problems, ["second"])
        self.assertEqual(pending_summary(s)["verified_count"], 1)
        self.assertEqual(pending_summary(s)["status"], "partial")
        self.assertEqual(current_approval(s)["approval_id"], "old-approval")
        with self.assertRaises(PublicationError):
            finalize(s, snap(row(m)), NOW)

    def test_changed_macrocycle_or_approval_blocks_stage_and_commit(self):
        m = manifest()
        for mutate in (
            lambda s: s["athlete_goals_v1"]["macrocycle_plan"].update(revision=2),
            lambda s: s["approved_coaching_weeks"]["old"].update(approval_id="changed"),
        ):
            s = state()
            mutate(s)
            with self.assertRaises(PublicationError):
                stage(s, m, NOW)
            s, _ = stage(state(), m, NOW)
            mutate(s)
            with self.assertRaises(PublicationError):
                finalize(s, snap(row(m)), NOW)

    def test_claimed_create_requires_reconciliation_not_duplicate_create(self):
        m = manifest(bound=False)
        s, _ = stage(state(), m, NOW)
        s, action = claim(s, "walk", snap(), NOW)
        self.assertEqual(action["action"], "create")
        self.assertFalse(action["request"]["add_google_meet"])
        self.assertEqual(action["request"]["attendees"], [])
        self.assertEqual(action["request"]["self_attendance"], "omit")
        self.assertEqual(preview(s, m, snap(), NOW)[0]["action"], "reconcile")
        with self.assertRaises(PublicationError):
            claim(s, "walk", snap(), NOW)
        # Accepted write with a lost response: a later unique readback recovers its ID.
        s, approval = finalize(s, snap(row(m, "created-once")), NOW)
        self.assertEqual(approval["plan"]["days"][0]["event_id"], "created-once")

    def test_ambiguous_created_events_require_human_reconciliation(self):
        m = manifest(bound=False)
        s, _ = stage(state(), m, NOW)
        s, _ = claim(s, "walk", snap(), NOW)
        with self.assertRaises(PublicationError):
            finalize(s, snap(row(m, "one"), row(m, "two")), NOW)

    def test_future_update_matches_expected_state_and_archives_previous_revision(self):
        s = published()
        prior = current_approval(s)
        m = manifest()
        m.update(revision=2, source_approval_id=prior["approval_id"])
        old = row(m)
        m["sessions"][0]["expected_event_hash"] = event_hash(old)
        m["sessions"][0]["event"]["description"] = "Updated approved dose"
        s, _ = stage(s, m, NOW)
        self.assertEqual(preview(s, m, snap(old), NOW)[0]["action"], "update")
        s, action = claim(s, "walk", snap(old), NOW)
        self.assertEqual(action["request"]["event_id"], "event-1")
        self.assertEqual(preview(s, m, snap(old), NOW)[0]["action"], "conflict")
        s, new = finalize(s, snap(row(m)), NOW)
        self.assertEqual(new["revision"], 2)
        self.assertEqual(s["approved_program_history_v1"][prior["approval_id"]], prior)

    def test_past_session_cannot_be_rewritten(self):
        m = manifest()
        existing = row(m)
        existing["start"]["dateTime"] = "2026-10-27T17:30:00-07:00"
        existing["end"]["dateTime"] = "2026-10-27T17:45:00-07:00"
        m["sessions"][0]["event"] = copy.deepcopy(existing)
        m["sessions"][0]["event"].pop("id")
        m["sessions"][0]["event"].pop("status")
        m["sessions"][0]["expected_event_hash"] = event_hash(existing)
        m["sessions"][0]["event"]["description"] = "New prescription"
        self.assertEqual(
            preview(state(), m, snap(existing), NOW)[0]["action"],
            "past_session_conflict",
        )

    def test_no_silent_removal_or_event_rebinding(self):
        s = published()
        old = current_approval(s)
        m = manifest()
        m.update(revision=2, source_approval_id=old["approval_id"])
        m["sessions"][0]["event_id"] = "other"
        with self.assertRaises(PublicationError):
            stage(s, m, NOW)
        m = manifest()
        m.update(
            revision=2,
            program_id="different-program",
            source_approval_id=old["approval_id"],
        )
        m["sessions"][0]["session_id"] = "different-session"
        with self.assertRaises(PublicationError):
            stage(s, m, NOW)

    def test_connector_readback_timezone_and_line_ending_noise_match(self):
        m = manifest()
        m["sessions"][0]["event"]["description"] = LIFT
        observed = row(m)
        observed["description"] = LIFT.replace("\n", "  \r\n") + "\n"
        observed["start"] = "2026-10-30T00:30:00Z"
        observed["end"] = "2026-10-30T00:45:00Z"
        self.assertEqual(event_hash(observed), event_hash(m["sessions"][0]["event"]))

    # descriptions are plain text with real newlines, laid out as paragraphs.
    def test_multi_paragraph_lift_and_run_descriptions_keep_their_lines(self):
        for text in (LIFT, RUN):
            m = manifest()
            m["sessions"][0]["event"]["description"] = text
            m = validate_manifest(m, "test-athlete")
            sent = connector_request(m["sessions"][0])["description"]
            self.assertEqual(sent, text)
            self.assertEqual(
                canonical_event(m["sessions"][0]["event"])["description"], text
            )
            paragraphs = sent.split("\n\n")
            self.assertGreaterEqual(len(paragraphs), 3)
            self.assertTrue(paragraphs[-1].startswith("Plan reference:"))
        self.assertIn("\n1. Sled push/pull", LIFT)
        self.assertIn("\n2. Barbell RDL", LIFT)

    def test_line_break_only_change_is_detected_on_republish(self):
        s = published()
        prior = current_approval(s)
        live = row(manifest())
        m = manifest()
        m.update(revision=2, source_approval_id=prior["approval_id"])
        m["sessions"][0]["event"]["description"] = "Easy 15 minutes.\n\nStop for pain."
        self.assertNotEqual(event_hash(live), event_hash(m["sessions"][0]["event"]))
        s, _ = stage(s, m, NOW)
        self.assertEqual(preview(s, m, snap(live), NOW)[0]["action"], "update")
        one_break = copy.deepcopy(m["sessions"][0]["event"])
        one_break["description"] = "Easy 15 minutes.\nStop for pain."
        self.assertNotEqual(
            event_hash(one_break), event_hash(m["sessions"][0]["event"])
        )

    def test_html_event_from_before_b44_is_rewritten_as_plain_text(self):
        # Live event and saved hash come from the old HTML + whitespace-collapsing form.
        html = "<p>Easy 15 minutes.</p><p>Stop for pain.</p>"
        s = published()
        prior = current_approval(s)
        live = row(manifest())
        live["description"] = html
        day = prior["plan"]["days"][0]
        day["event"]["description"] = html
        day["verified_event_hash"] = LEGACY_HASH
        m = manifest()
        m.update(revision=2, source_approval_id=prior["approval_id"])
        m["sessions"][0]["event"]["description"] = "Easy 15 minutes.\n\nStop for pain."
        s, _ = stage(s, m, NOW)
        action = preview(s, m, snap(live), NOW)[0]
        self.assertEqual(action["action"], "update")
        self.assertNotIn("<p>", action["request"]["description"])
        # Drift from the saved state is still a conflict, not an overwrite.
        live["description"] = "<p>Edited by hand.</p>"
        self.assertEqual(preview(s, m, snap(live), NOW)[0]["action"], "conflict")

    def test_new_html_descriptions_are_rejected(self):
        m = manifest(bound=False)
        m["sessions"][0]["event"]["description"] = "<p>Easy 15 minutes.</p>"
        with self.assertRaisesRegex(PublicationError, "calendar_description_html"):
            validate_manifest(m, "test-athlete")
        for text in (
            "Effort <5/10 & stop for pain.",
            "Keep HR < a 150 ceiling.\nPace > 9:30 is fine.",
            "Effort <i.e. easy, 3/10>",
        ):
            m["sessions"][0]["event"]["description"] = text
            validate_manifest(m, "test-athlete")
        m = manifest()
        m["sessions"][0]["event"]["description"] = "<p></p>"
        with self.assertRaisesRegex(PublicationError, "invalid_calendar_event"):
            validate_manifest(m, "test-athlete")

    def test_multiday_travel_expands_local_zone_schedule(self):
        m = manifest()
        s = m["sessions"][0]
        s.update(kind="travel", zone="Pacific/Auckland")
        s["event"].update(start={"date": "2026-10-29"}, end={"date": "2026-10-31"})
        staged, _ = stage(state(), m, NOW)
        _, approval = finalize(staged, snap(row(m)), NOW)
        rows = approval["implementation_state"]["publication_receipt"]["schedule"]
        self.assertEqual([r["date"] for r in rows], ["2026-10-29", "2026-10-30"])
        self.assertTrue(
            all(r["zone"] == "Pacific/Auckland" and r["allDay"] for r in rows)
        )

    def test_another_plan_cannot_take_over_partial_publication(self):
        m = manifest()
        s, _ = stage(state(), m, NOW)
        changed = copy.deepcopy(m)
        changed["title"] = "Different"
        with self.assertRaises(PublicationError):
            stage(s, changed, NOW)


class CompletionTrackingTests(unittest.TestCase):
    """planned runs and lifts are tracked unless explicitly opted out."""

    def publish(self, sessions):
        m = validate_manifest(raw_manifest(sessions), "test-athlete")
        s, _ = stage(state(), m, NOW)
        rows = [
            {**copy.deepcopy(x["event"]), "id": f"ev-{x['session_id']}"}
            for x in m["sessions"]
        ]
        for x in m["sessions"]:
            s = claim(s, x["session_id"], snap(), NOW)[0]
        for r in rows:
            r["status"] = "confirmed"
        s, approval = finalize(s, snap(*rows), NOW)
        receipt = approval["implementation_state"]["publication_receipt"]
        return (
            {d["session_id"]: d["track_completion"] for d in approval["plan"]["days"]},
            {d["title"]: d["track_completion"] for d in receipt["schedule"]},
        )

    def test_run_and_lift_without_flag_are_tracked(self):
        days, schedule = self.publish(
            [session("run", "run"), session("lift", "lift", day="2026-10-30")]
        )
        self.assertEqual(days, {"run": True, "lift": True})
        self.assertEqual(schedule, {"PT - run": True, "PT - lift": True})

    def test_explicit_opt_out_stays_untracked(self):
        days, schedule = self.publish([session("run", "run", track_completion=False)])
        self.assertEqual(days, {"run": False})
        self.assertEqual(schedule, {"PT - run": False})

    def test_sessions_that_are_not_runs_or_lifts_stay_untracked(self):
        kinds = ["walk", "hike", "recovery", "review", "mobility"]
        dates = ["2026-10-29", "2026-10-30", "2026-10-31", "2026-11-01", "2026-11-02"]
        days, _ = self.publish(
            [session(k, k, day=d) for k, d in zip(kinds, dates, strict=True)]
        )
        self.assertEqual(days, {k: False for k in kinds})
        for k in kinds:
            with self.assertRaises(PublicationError):
                validate_manifest(
                    raw_manifest([session(k, k, track_completion=True)]),
                    "test-athlete",
                )

    def test_flag_must_be_a_boolean(self):
        for bad in (None, "false", 0):
            with self.assertRaises(PublicationError):
                validate_manifest(
                    raw_manifest([session("run", "run", track_completion=bad)]),
                    "test-athlete",
                )

    def test_unvalidated_session_resolves_the_same_default(self):
        self.assertTrue(completion_tracked({"kind": "run"}))
        self.assertTrue(completion_tracked({"kind": "lift"}))
        self.assertFalse(completion_tracked({"kind": "walk"}))
        self.assertFalse(completion_tracked({"kind": "run", "track_completion": False}))

    def test_republish_keeps_deliberate_opt_outs(self):
        approval = {
            "plan": {
                "days": [
                    session("opted-out", "run", track_completion=False),
                    session("legacy-day", "run"),
                    session("tracked", "lift", track_completion=True),
                    session("walk", "walk", track_completion=False),
                ]
            }
        }
        sessions = [
            session("opted-out", "run"),
            session("legacy-day", "run"),
            session("tracked", "lift"),
            session("walk", "walk"),
            session("new", "run"),
        ]
        self.assertEqual(keep_opt_outs(sessions, approval), ["opted-out"])
        m = validate_manifest(raw_manifest(sessions), "test-athlete")
        self.assertEqual(
            {s["session_id"]: s["track_completion"] for s in m["sessions"]},
            {
                "opted-out": False,
                "legacy-day": True,  # legacy record without the flag: new default
                "tracked": True,
                "walk": False,
                "new": True,
            },
        )

    def test_republish_can_turn_tracking_back_on_explicitly(self):
        approval = {"plan": {"days": [session("run", "run", track_completion=False)]}}
        sessions = [session("run", "run", track_completion=True)]
        self.assertEqual(keep_opt_outs(sessions, approval), [])
        self.assertTrue(sessions[0]["track_completion"])
        self.assertEqual(keep_opt_outs([session("run", "run")], None), [])

    def test_calendar_only_file_stage_keeps_opt_outs_and_reports_them(self):
        from trainer.commands.publish_training import run

        class Store:
            def __init__(self, value):
                self.state = value

            def read(self):
                return copy.deepcopy(self.state)

            def mutate(self, operation):
                self.state, result = operation(self.read())
                return result

        before = state()
        before["approved_coaching_weeks"]["old"]["plan"]["days"] = [
            session("opted-out", "run", track_completion=False)
        ]
        store = Store(before)
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "manifest.json"
            path.write_text(
                json.dumps(
                    raw_manifest(
                        [
                            session("opted-out", "run"),
                            session("new", "lift", day="2026-10-30"),
                        ]
                    )
                )
            )
            args = SimpleNamespace(
                command="stage", plan=None, file=path, athlete="test-athlete"
            )
            result = run(args, None, store, NOW)
        self.assertEqual(result["status"], "staged")
        self.assertEqual(result["tracking_opt_outs_kept"], ["opted-out"])
        staged = store.state["coaching_publication_v1"]["pending"]["manifest"]
        self.assertEqual(
            {s["session_id"]: s["track_completion"] for s in staged["sessions"]},
            {"opted-out": False, "new": True},
        )

    def test_all_day_run_schedule_matches_its_day(self):
        run = session("run", "run")
        run["event"].update(start={"date": "2026-10-31"}, end={"date": "2026-11-01"})
        days, schedule = self.publish([run])
        self.assertEqual(days, {"run": True})
        self.assertEqual(schedule, {"PT - run": True})

    def test_malformed_session_ids_are_left_to_validation(self):
        bad = session("x", "run")
        bad["session_id"] = ["x"]
        self.assertEqual(keep_opt_outs([bad], {"plan": {"days": [bad]}}), [])
