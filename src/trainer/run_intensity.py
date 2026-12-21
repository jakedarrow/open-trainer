"""Post-run intensity check: was a prescribed easy run actually easy?

Information for the coach and the athlete only. There is no readiness score and no
plan change. Each verdict lists the plain reasons behind it.

Data limits: the workout table holds whole-workout averages only (duration,
distance, average HR). There are no HR samples or per-interval splits, so
average pace includes the walk breaks. Jog pace is an estimate from the
prescribed jog/walk structure and an assumed brisk walking pace; it only adds a
note. "Harder" needs average HR elevation, an average pace (walks included)
already faster than the jog limit, or a clearly longer session.
"""

from datetime import timedelta
import os
import re
import statistics
from zoneinfo import ZoneInfo

from trainer.trainer_core import instant as _instant
from trainer import state_store

CALCULATION_VERSION = 1
SETTING_ENV = "RUN_INTENSITY_HEADS_UP_ENABLED"

METERS_PER_MILE = 1609.344
HR_ELEVATION_BPM = 10  # meaningful rise over the easy baseline
BASELINE_DAYS = 28  # look back this far for comparable easy runs
BASELINE_MAX_RUNS = 5  # most recent comparable runs used
BASELINE_MIN_RUNS = 2  # fewer than this -> no baseline
BASELINE_MIN_DURATION_MIN = 10
PACE_MATCH_SECONDS = 90  # prefer baseline runs within +/- this average pace
ASSUMED_WALK_SECONDS_PER_MILE = 900  # brisk 15:00/mi walk
STRUCTURE_TOLERANCE = (
    0.15  # actual duration must be this close to prescribed to estimate jog pace
)
DURATION_OVER_FLAG = 0.20  # more than 20% longer than prescribed counts as harder
EASY_WORDS = re.compile(r"\b(easy|full[- ]sentence|conversational)\b", re.I)
INSTRUCTION_PACE = re.compile(r"faster than (\d{1,2}):([0-5]\d)\s*/\s*mi", re.I)

LIMITATIONS = [
    "No HR samples or per-interval splits are stored: pace is the whole-workout average including walk breaks.",
    "Jog pace is an estimate from the prescribed jog/walk structure, assuming every walk segment was walked "
    "at 15:00/mi; it is skipped when the actual duration is not within 15% of the prescription. "
    "An estimate faster than the limit is a note, not a harder verdict: extra jogging gives the same numbers.",
    "HR baseline is the median of recent prescribed easy runs, not a lab or zone test.",
    "Information only: no readiness score, no plan change, no symptom clearance.",
]


def enabled(environ=None):
    if environ is not None:
        return str(environ.get(SETTING_ENV, "")).strip().lower() == "true"
    from trainer import settings

    try:
        loaded = settings.load().get("features", {})
    except settings.SettingsError:
        loaded = {}
    if "run_intensity_heads_up" in loaded:
        return bool(loaded["run_intensity_heads_up"])
    return str(os.environ.get(SETTING_ENV, "")).strip().lower() == "true"


def _number(value):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def mmss(seconds):
    seconds = int(round(seconds))
    return f"{seconds // 60}:{seconds % 60:02d}"


def pace_seconds_per_mile(duration_min, distance_meters):
    duration, distance = _number(duration_min), _number(distance_meters)
    if not duration or not distance:
        return None
    return duration * 60 / (distance / METERS_PER_MILE)


def prescription_summary(run):
    """Totals and pace alert from a validated Watch run (public contract form)."""
    jog = walk = 0
    for x in run["intervals"]:
        jog += x["work_seconds"] * x["repetitions"]
        walk += x["recovery_seconds"] * x["repetitions"]
    walk += run["warmup_seconds"] + run["cooldown_seconds"]
    limits = [
        x["work_pace_limit"]["fastest_seconds_per_mile"]
        for x in run["intervals"]
        if x.get("work_pace_limit")
    ]
    limit, source = (min(limits), "watch_pace_alert") if limits else (None, None)
    if limit is None:
        found = INSTRUCTION_PACE.search(run.get("instructions", ""))
        if found:
            limit, source = (
                int(found.group(1)) * 60 + int(found.group(2)),
                "instructions_text",
            )
    text = f"{run.get('title', '')} {run.get('instructions', '')}"
    return {
        "title": run.get("title"),
        "scheduled_at": run.get("scheduled_at"),
        "total_seconds": jog + walk,
        "jog_seconds": jog,
        "walk_seconds": walk,
        "pace_limit_seconds_per_mile": limit,
        "pace_limit_source": source,
        "easy": bool(limits) or bool(EASY_WORDS.search(text)),
    }


def match_prescription(session, approvals, review_sessions=None):
    """The prescribed run for this workout, or None.

    A post-workout review snapshot (taken when the run was first seen) wins;
    otherwise use the approved week covering that local date with the latest
    start, so a revised week supersedes the older one.
    """
    aliases = {f"{s['source']}:{s['external_id']}" for s in session.get("sources", [])}
    for s in (review_sessions or {}).values():
        if s.get("planned_run") and aliases & set(s.get("aliases", [])):
            return {
                "run": s["planned_run"],
                "approval_id": s.get("approval_id"),
                "source": "post_workout_review_snapshot",
            }
    from trainer.running_workout_delivery import RunningPlanError, validate_document

    start = _instant(session["start_time"])
    best = None
    for approval in (approvals or {}).values():
        doc = (
            (approval or {})
            .get("implementation_state", {})
            .get("watch_running_workouts")
        )
        if approval.get("status") != "approved" or not doc:
            continue
        try:
            # Validate run contents against the document's own dates: older documents
            # predate the whole-program Watch window, but their prescriptions still stand.
            window = {
                "target_start": doc.get("week_start"),
                "target_end": doc.get("week_end"),
            }
            runs = validate_document(
                doc, {**approval, "plan": {**approval.get("plan", {}), **window}}
            )["workouts"]
        except RunningPlanError:
            continue
        for run in runs:
            zone = ZoneInfo(run["timezone"])
            if (
                start.astimezone(zone).date()
                != _instant(run["scheduled_at"]).astimezone(zone).date()
            ):
                continue
            rank = (
                approval["plan"]["target_start"],
                str(approval.get("approved_at") or ""),
            )
            if best is None or rank > best[0]:
                best = (
                    rank,
                    {
                        "run": run,
                        "approval_id": approval["approval_id"],
                        "source": "approved_coaching_weeks",
                    },
                )
    return best[1] if best else None


def baseline(session, pace, candidates):
    """Median HR of recent comparable easy runs before this one."""
    start = _instant(session["start_time"])
    prior = sorted(
        (
            c
            for c in candidates
            if start - timedelta(days=BASELINE_DAYS) <= c["start"] < start
        ),
        key=lambda c: c["start"],
        reverse=True,
    )
    basis = "recent_easy_runs"
    if pace is not None:
        matched = [
            c
            for c in prior
            if c["pace"] is not None and abs(c["pace"] - pace) <= PACE_MATCH_SECONDS
        ]
        if len(matched) >= BASELINE_MIN_RUNS:
            prior, basis = matched, "pace_matched_easy_runs"
    prior = prior[:BASELINE_MAX_RUNS]
    if len(prior) < BASELINE_MIN_RUNS:
        return {
            "status": "insufficient_history",
            "runs_found": len(prior),
            "min_runs": BASELINE_MIN_RUNS,
            "lookback_days": BASELINE_DAYS,
        }
    return {
        "status": "ok",
        "basis": basis,
        "median_bpm": round(statistics.median(c["hr"] for c in prior), 1),
        "lookback_days": BASELINE_DAYS,
        "evidence_refs": [c["ref"] for c in prior],
    }


def assess(session, match, candidates=()):
    """Verdict for one completed run. `candidates` are prior prescribed easy runs."""
    ref = session.get("evidence_ref")
    duration = _number(session.get("duration_min"))
    hr = _number(session.get("avg_heart_rate_bpm"))
    pace = pace_seconds_per_mile(duration, session.get("distance_meters"))
    result = {
        "evidence_ref": ref,
        "start_time": str(session["start_time"]),
        "workout_type": session.get("workout_type"),
        "actual": {
            "duration_min": round(duration, 2) if duration else None,
            "distance_meters": _number(session.get("distance_meters")),
            "avg_heart_rate_bpm": hr,
            "avg_pace_per_mile": mmss(pace) if pace else None,
            "avg_pace_includes_walks": True,
            # Apple Watch effort (1-10). None means no score, not an easy run.
            "effort_score": {
                "apple_estimate": _number(session.get("effort_score_estimated")),
                "watch_rating": _number(session.get("effort_score_user")),
            },
        },
    }
    if not match:
        result.update(
            verdict="unknown",
            summary="unknown: no prescribed run that day",
            reasons=["no_prescribed_run_matched"],
        )
        return result
    plan = prescription_summary(match["run"])
    result["prescribed"] = {
        **plan,
        "approval_id": match.get("approval_id"),
        "match_source": match["source"],
    }
    harder, notes = [], []

    # Duration
    prescribed_min = plan["total_seconds"] / 60
    duration_check = {"prescribed_min": round(prescribed_min, 1)}
    if duration:
        diff = duration - prescribed_min
        duration_check.update(
            difference_min=round(diff, 1), ratio=round(duration / prescribed_min, 2)
        )
        if diff > prescribed_min * DURATION_OVER_FLAG:
            duration_check["status"] = "longer"
            harder.append(f"{diff:.0f} min longer than prescribed")
        elif diff < -prescribed_min * STRUCTURE_TOLERANCE:
            duration_check["status"] = "shorter"
            notes.append(f"{-diff:.0f} min shorter than prescribed")
        else:
            duration_check["status"] = "as_prescribed"
    else:
        duration_check["status"] = "unknown"
    result["duration_check"] = duration_check

    # Pace
    limit = plan["pace_limit_seconds_per_mile"]
    pace_check = {
        "limit_per_mile": mmss(limit) if limit else None,
        "limit_source": plan["pace_limit_source"],
        "avg_pace_per_mile": mmss(pace) if pace else None,
        "avg_pace_includes_walks": True,
        "estimated_jog_pace_per_mile": None,
    }
    jog_pace = None
    if (
        pace
        and duration
        and plan["jog_seconds"]
        and abs(duration / prescribed_min - 1) <= STRUCTURE_TOLERANCE
    ):
        walk_miles = plan["walk_seconds"] / ASSUMED_WALK_SECONDS_PER_MILE
        jog_miles = (
            _number(session.get("distance_meters")) / METERS_PER_MILE - walk_miles
        )
        if jog_miles > 0:
            jog_pace = plan["jog_seconds"] / jog_miles
            pace_check.update(
                estimated_jog_pace_per_mile=mmss(jog_pace),
                estimate_assumes_walk_per_mile=mmss(ASSUMED_WALK_SECONDS_PER_MILE),
            )
    if not pace:
        pace_check["status"] = "unknown_missing_distance"
    elif not limit:
        pace_check["status"] = "no_pace_limit_prescribed"
    elif pace < limit:
        # Walk breaks only slow the average, so the jogs were faster still.
        pace_check["status"] = "exceeded"
        harder.append(
            f"avg pace {mmss(pace)}/mi including walks was faster than the {mmss(limit)}/mi limit"
        )
    elif jog_pace is not None and jog_pace < limit:
        # Not proof: extra jogging in the walk segments or a faster walk gives the same numbers.
        pace_check["status"] = "possibly_exceeded"
        notes.append(
            f"jogs possibly faster than the {mmss(limit)}/mi limit: about {mmss(jog_pace)}/mi "
            f"if every walk segment was walked at {mmss(ASSUMED_WALK_SECONDS_PER_MILE)}/mi"
        )
    elif jog_pace is not None:
        pace_check["status"] = "within_limit"
    else:
        pace_check["status"] = "average_within_limit_jog_pace_unknown"
    result["pace_check"] = pace_check

    # Heart rate
    if hr is None:
        hr_check = {"status": "missing_hr"}
    else:
        base = baseline(session, pace, candidates)
        hr_check = {"baseline": base}
        if base["status"] != "ok":
            hr_check["status"] = "no_baseline"
        else:
            delta = round(hr - base["median_bpm"], 1)
            hr_check.update(delta_bpm=delta, threshold_bpm=HR_ELEVATION_BPM)
            if delta >= HR_ELEVATION_BPM:
                hr_check["status"] = "elevated"
                harder.insert(0, f"avg HR +{delta:.0f} bpm over your easy baseline")
            else:
                hr_check["status"] = "normal"
    result["hr_check"] = hr_check

    if harder:
        verdict, summary = (
            "harder_than_prescribed",
            "harder than prescribed: " + "; ".join(harder),
        )
    elif hr is None:
        verdict, summary = "unknown", "unknown: missing HR"
    elif hr_check["status"] == "no_baseline" and pace_check["status"] not in (
        "within_limit",
    ):
        verdict, summary = (
            "unknown",
            "unknown: not enough recent easy runs for an HR baseline",
        )
    else:
        verdict, summary = "easy_as_prescribed", "easy as prescribed"
    if notes:
        summary += " (" + "; ".join(notes) + ")"
    result.update(verdict=verdict, summary=summary, reasons=harder + notes)
    return result


def evaluate(rows, approvals, review_sessions=None, since=None):
    """Verdicts for run workouts starting at or after `since`, newest first.

    `rows` should reach back BASELINE_DAYS before `since` so baselines exist.
    """
    from trainer.trainer_metrics import group_workouts

    sessions = sorted(
        (s for s in group_workouts(rows, []) if s["kind"] == "run"),
        key=lambda s: _instant(s["start_time"]),
    )
    candidates, results = [], []
    for s in sessions:
        match = match_prescription(s, approvals, review_sessions)
        verdict = assess(s, match, candidates)
        if since is None or _instant(s["start_time"]) >= since:
            results.append(verdict)
        hr, duration = (
            _number(s.get("avg_heart_rate_bpm")),
            _number(s.get("duration_min")),
        )
        if (
            match
            and hr
            and duration
            and duration >= BASELINE_MIN_DURATION_MIN
            and prescription_summary(match["run"])["easy"]
        ):
            candidates.append(
                {
                    "start": _instant(s["start_time"]),
                    "hr": hr,
                    "ref": s["evidence_ref"],
                    "pace": pace_seconds_per_mile(duration, s.get("distance_meters")),
                }
            )
    return list(reversed(results))


def coverage(verdicts):
    counts = {}
    for v in verdicts:
        counts[v["verdict"]] = counts.get(v["verdict"], 0) + 1
    return {
        "runs": len(verdicts),
        "matched_to_prescription": sum("prescribed" in v for v in verdicts),
        "with_hr": sum(v["actual"]["avg_heart_rate_bpm"] is not None for v in verdicts),
        "with_distance": sum(
            v["actual"]["distance_meters"] is not None for v in verdicts
        ),
        "verdicts": counts,
    }


def fetch(cursor, athlete, since, until):
    """Run rows (with baseline lookback), approved weeks and review snapshots. Read-only."""
    cursor.execute(
        """SELECT source,external_id,workout_type,start_time,end_time,duration_min,distance_meters,
        avg_heart_rate_bpm,effort_score_estimated,effort_score_user,notes
        FROM workout WHERE athlete_id=%s AND lower(workout_type) IN ('running','run')
        AND start_time>=%s AND end_time<=%s ORDER BY start_time LIMIT 1001""",
        (athlete, since - timedelta(days=BASELINE_DAYS), until),
    )
    rows = [dict(r) for r in cursor.fetchall()]
    state = state_store.run_review_inputs(cursor, athlete)
    return {
        "rows": rows[:1000],
        "truncated": len(rows) > 1000,
        "approvals": state.get("approvals") or {},
        "review_sessions": state.get("sessions") or {},
    }


def heads_up(verdict):
    """One short Discord sentence for a harder-than-prescribed run, else None."""
    if verdict.get("verdict") != "harder_than_prescribed":
        return None
    hr, pace = verdict.get("hr_check", {}), verdict.get("pace_check", {})
    if hr.get("status") == "elevated":
        lead = f"avg HR was {hr['delta_bpm']:.0f} bpm above your recent easy runs"
    elif pace.get("status") == "exceeded":
        lead = f"your average pace including walks ({pace['avg_pace_per_mile']}/mi) was faster than the {pace['limit_per_mile']}/mi jog alert"
    else:
        lead = "it ran " + verdict["reasons"][0]
    return f"Heads-up: {lead}. Did it feel harder than easy?"


def annotate_post_prompts(state, store, now, environ=None):
    """Hook for post_workout_review.tick: add one heads-up sentence to pending post-run check-ins.

    Disabled unless RUN_INTENSITY_HEADS_UP_ENABLED=true. Never sends a message itself,
    never edits a sent or in-flight message, and checks each check-in once.
    """
    if not enabled(environ):
        return 0
    pending = [
        (k, e)
        for k, e in state.get("outbox", {}).items()
        if k.startswith("post:")
        and e.get("status") == "pending"
        and not e.get("intensity_checked")
        and state["sessions"].get(e.get("session_id"), {}).get("kind") == "run"
    ]
    if not pending:
        return 0
    since = min(
        _instant(state["sessions"][e["session_id"]]["start_time"]) for _, e in pending
    )
    try:
        with store.db.get_cursor() as c:
            data = fetch(c, store.athlete, since - timedelta(hours=1), now)
        verdicts = evaluate(
            data["rows"],
            data["approvals"],
            state["sessions"],
            since - timedelta(hours=1),
        )
    except Exception:  # noqa: BLE001 - the heads-up must never block the check-in
        # The check-in itself matters more than the heads-up: never block delivery.
        return 0
    added = 0
    for _, event in pending:
        session = state["sessions"][event["session_id"]]
        refs = {"workout:" + a for a in session.get("aliases", [])}
        verdict = next((v for v in verdicts if v["evidence_ref"] in refs), None)
        event["intensity_checked"] = True
        if not verdict:
            continue
        session["intensity_check"] = {
            "verdict": verdict["verdict"],
            "summary": verdict["summary"],
            "calculation_version": CALCULATION_VERSION,
        }
        sentence = heads_up(verdict)
        if sentence:
            session["intensity_check"]["heads_up"] = (
                sentence  # a catch-up check-in carries it over
            )
            head, sep, tail = event["content"].partition("\n\n")
            event["content"] = (head + " " + sentence + sep + tail)[:1900]
            added += 1
    return added
