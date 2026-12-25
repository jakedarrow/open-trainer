"""Plan-vs-actual comparison and week-over-week lift progression (read-only).

Prescriptions come only from structured sources: the dated sessions of approved
programs (current approvals plus approved_program_history_v1), their Calendar
event times, typed Watch run documents, and Hevy routine specs (stored at
publication, or read back from Hevy on request). Calendar description prose is
never parsed: without a structured routine spec the lift prescription is unknown.

A scheduled session with no synced workout is "unknown", never "skipped".
Matching is descriptive; it does not judge compliance, readiness or safety.
"""

from datetime import date, datetime, time, timedelta
from itertools import pairwise
import re
from zoneinfo import ZoneInfo

from trainer import exercise_library
from trainer.trainer_core import instant
from trainer import state_store

VERSION = 2  # 2: a lift matches the routine it names, even on another day
KG_TO_LB = 2.2046226218
TRACKED_KINDS = ("run", "lift")
MOVED_DAYS = 7  # how far from its planned date a named routine can be done
# "Thu Jan 10 • Upper": the date a published routine was planned for, and its name.
DATED_TITLE = re.compile(
    r"^\s*(?:mon|tue|wed|thu|fri|sat|sun)[a-z]*,?\s+"
    r"(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\s+(\d{1,2})\s*•\s*(.+)$",
    re.IGNORECASE,
)
MONTHS = "jan feb mar apr may jun jul aug sep oct nov dec".split()


def lb(kg):
    return None if kg is None else round(float(kg) * KG_TO_LB, 1)


def _local_day(moment, zone):
    return instant(moment).astimezone(ZoneInfo(zone)).date()


def _event_bounds(event):
    """Aware start/end from structured Calendar times; all-day events have none."""
    start, end = (event or {}).get("start") or {}, (event or {}).get("end") or {}
    if start.get("dateTime") and end.get("dateTime"):
        return instant(start["dateTime"]), instant(end["dateTime"])
    return None, None


# --------------------------------------------------------------------------
# Approved programs
# --------------------------------------------------------------------------


def programs_from_state(weeks, history):
    """Normalize approvals with dated sessions; older undated formats are reported."""
    programs, undated, seen = [], [], set()
    rows = [("approved_coaching_weeks", a) for a in (weeks or {}).values()]
    rows += [("approved_program_history_v1", a) for a in (history or {}).values()]
    for origin, a in rows:
        if (
            not isinstance(a, dict)
            or a.get("status") != "approved"
            or not a.get("approved_at")
        ):
            continue
        aid = a.get("approval_id")
        if aid in seen:
            continue
        seen.add(aid)
        plan = a.get("plan") or {}
        days = [
            d for d in plan.get("days", []) if isinstance(d, dict) and d.get("date")
        ]
        if not days or not plan.get("target_start") or not plan.get("target_end"):
            undated.append(aid)
            continue
        state = a.get("implementation_state") or {}
        routines = state.get("hevy_routines") or {}
        programs.append(
            {
                "approval_id": aid,
                "program_id": a.get("program_id"),
                "revision": a.get("revision"),
                "approved_at": instant(a["approved_at"]),
                "origin": origin,
                "start": date.fromisoformat(plan["target_start"]),
                "end": date.fromisoformat(plan["target_end"]),
                "days": days,
                "routine_ids": dict(routines.get("routines") or {}),
                "routine_specs": dict(routines.get("routine_specs") or {}),
                "watch": (state.get("watch_running_workouts") or {}).get("workouts")
                or [],
            }
        )
    return programs, sorted(x for x in undated if x)


def effective_program(programs, day, zone):
    """The approval in force on a day: the latest approved before that local day ended."""
    covering = [p for p in programs if p["start"] <= day <= p["end"]]
    if not covering:
        return None, 0
    day_end = datetime.combine(day + timedelta(days=1), time(), ZoneInfo(zone))
    before = [p for p in covering if p["approved_at"] < day_end]
    chosen = (
        max(before, key=lambda p: p["approved_at"])
        if before
        else min(covering, key=lambda p: p["approved_at"])
    )
    return chosen, len(covering) - 1


def watch_minutes(program, start):
    """Planned run length from the typed Watch document matching the event start."""
    if start is None:
        return None, None
    for w in program["watch"]:
        try:
            if instant(w["scheduled_at"]) != start:
                continue
            total = (
                w["warmup_seconds"]
                + w["cooldown_seconds"]
                + sum(
                    i["repetitions"] * (i["work_seconds"] + i["recovery_seconds"])
                    for i in w["intervals"]
                )
            )
            return round(total / 60, 1), w.get("id")
        except (KeyError, TypeError, ValueError):
            return None, None
    return None, None


def planned_session(program, day):
    start, end = _event_bounds(day.get("event"))
    minutes, source, watch_id = None, None, None
    if day.get("kind") == "run":
        minutes, watch_id = watch_minutes(program, start)
        source = "watch_workout" if minutes is not None else None
    if minutes is None and start is not None:
        minutes, source = (
            round((end - start).total_seconds() / 60, 1),
            "calendar_event_times",
        )
    result = {
        "session_id": day.get("session_id"),
        "kind": day.get("kind"),
        "title": (day.get("event") or {}).get("summary"),
        "start_time": start.isoformat() if start else None,
        "end_time": end.isoformat() if end else None,
        "planned_duration_min": minutes,
        "planned_duration_source": source,
        "conditional": bool(day.get("conditional"))
        or day.get("track_completion") is False,
    }
    if watch_id:
        result["watch_workout_id"] = watch_id
    return result


# --------------------------------------------------------------------------
# Lift prescriptions (structured Hevy routine data only)
# --------------------------------------------------------------------------


def routine_exercises(spec):
    """Hevy routine exercise shape -> prescribed working sets per exercise."""
    result = []
    for ex in spec.get("exercises") or []:
        title = ex.get("title") or ex.get("exercise_title")
        if not title:
            continue
        sets = []
        for s in ex.get("sets") or []:
            if str(s.get("type") or s.get("set_type") or "normal").lower() == "warmup":
                continue
            rng = s.get("rep_range") or {}
            low = s.get("reps") if s.get("reps") is not None else rng.get("start")
            high = s.get("reps") if s.get("reps") is not None else rng.get("end")
            sets.append(
                {
                    "reps_min": low,
                    "reps_max": high,
                    "weight_kg": s.get("weight_kg") or None,
                    "duration_seconds": s.get("duration_seconds") or None,
                }
            )
        result.append({"exercise_title": title, "sets": sets})
    return result


def lift_prescription(program, session_id, start, routines):
    """Prefer a spec stored at publication; else a Hevy readback that predates the session."""
    rid = program["routine_ids"].get(session_id)
    stored = program["routine_specs"].get(session_id)
    if isinstance(stored, dict) and stored.get("exercises"):
        return {
            "source": "stored_routine_spec",
            "status": "available",
            "routine_id": rid or stored.get("routine_id"),
            "captured_at": stored.get("captured_at"),
            "exercises": routine_exercises(stored),
        }
    if not rid:
        return {
            "source": None,
            "status": "unknown",
            "routine_id": None,
            "reason": "No Hevy routine is linked to this session ID; Calendar prose is not parsed.",
        }
    if routines is None:
        return {
            "source": None,
            "status": "unknown",
            "routine_id": rid,
            "reason": "Routine spec not stored; rerun with --external to read the Hevy routine (read-only).",
        }
    fetched = routines.get(rid)
    if not fetched or fetched.get("status") != "ok":
        return {
            "source": "hevy_routine_readback",
            "status": "unknown",
            "routine_id": rid,
            "reason": "Hevy routine could not be read.",
        }
    spec = fetched["routine"]
    updated = spec.get("updated_at")
    result = {
        "source": "hevy_routine_readback",
        "routine_id": rid,
        "routine_title": spec.get("title"),
        "routine_updated_at": updated,
        "exercises": routine_exercises(spec),
    }
    if updated and start and instant(updated) >= start:
        # Hevy can overwrite a routine with the values just performed when a
        # workout finishes, so loads/reps read now may be the actuals.
        result.update(
            status="modified_after_session",
            reason="Routine was edited after the session started; prescribed reps/loads are unknown "
            "and the exercise list may have changed.",
        )
    else:
        result["status"] = "available"
    return result


def working_sets(session):
    by_title = {}
    for s in session.get("sets") or []:
        if str(s.get("set_type") or "normal").lower() == "warmup":
            continue
        title = s.get("exercise_title") or "Untitled exercise"
        by_title.setdefault(title, []).append(s)
    result = []
    for title, rows in by_title.items():
        rows.sort(key=lambda r: (r.get("set_order") or 0, r.get("external_id") or ""))
        result.append(
            {
                "exercise_title": title,
                "set_count": len(rows),
                "sets": [
                    {
                        "reps": r.get("reps"),
                        "weight_kg": r.get("weight_kg"),
                        "weight_lb": lb(r.get("weight_kg")),
                    }
                    for r in rows
                ],
            }
        )
    return result


def _identity(title, library, index):
    key = exercise_library.resolve(title, index=index)
    pattern = library[key].get("movement_pattern") if key else None
    return (key or exercise_library.exercise_name(title)), pattern


def _prescribed_view(item, include_dose):
    view = {"exercise_title": item["exercise_title"], "set_count": len(item["sets"])}
    if include_dose:
        weights = [s["weight_kg"] for s in item["sets"] if s["weight_kg"] is not None]
        lows = [s["reps_min"] for s in item["sets"] if s["reps_min"] is not None]
        highs = [s["reps_max"] for s in item["sets"] if s["reps_max"] is not None]
        durations = [
            s["duration_seconds"] for s in item["sets"] if s["duration_seconds"]
        ]
        view.update(
            reps_min=min(lows) if lows else None,
            reps_max=max(highs) if highs else None,
            weight_kg=max(weights) if weights else None,
            weight_lb=lb(max(weights)) if weights else None,
        )
        if durations:
            view["duration_seconds"] = max(durations)
    return view


def compare_exercise(prescribed, actual, include_dose):
    result = {
        "prescribed": _prescribed_view(prescribed, include_dose),
        "actual": actual,
        "set_count_delta": actual["set_count"] - len(prescribed["sets"]),
    }
    if not include_dose:
        result["dose_comparison"] = "unknown"
        return result
    view = result["prescribed"]
    loads = [s["weight_kg"] for s in actual["sets"] if s["weight_kg"] is not None]
    if view["weight_kg"] is not None and loads:
        top = max(loads)
        result.update(
            top_load_delta_kg=round(top - view["weight_kg"], 2),
            top_load_delta_lb=round(lb(top) - view["weight_lb"], 1),
        )
    counts = {"above": 0, "within": 0, "below": 0, "unknown": 0}
    for s in actual["sets"]:
        if s["reps"] is None or view["reps_min"] is None:
            counts["unknown"] += 1
        elif s["reps"] < view["reps_min"]:
            counts["below"] += 1
        elif view["reps_max"] is not None and s["reps"] > view["reps_max"]:
            counts["above"] += 1
        else:
            counts["within"] += 1
    result["reps_vs_target_sets"] = counts
    return result


def compare_lift(prescription, actual_session, library, index):
    actual = working_sets(actual_session)
    result = {
        "prescription": {k: v for k, v in prescription.items() if k != "exercises"},
        "actual_exercises": actual,
    }
    if not actual_session.get("sets"):
        result["exercise_comparison"] = "unknown"
        result["reason"] = (
            "No Hevy set detail synced for this lift (HealthKit-only record)."
        )
        return result
    if prescription["status"] == "unknown":
        result["exercise_comparison"] = "unknown"
        return result
    include_dose = prescription["status"] == "available"
    planned = [
        dict(p, _id=_identity(p["exercise_title"], library, index))
        for p in prescription["exercises"]
    ]
    done = [dict(a, _id=_identity(a["exercise_title"], library, index)) for a in actual]
    rows, used = [], set()
    for p in planned:
        match = next(
            (
                i
                for i, a in enumerate(done)
                if i not in used and a["_id"][0] == p["_id"][0]
            ),
            None,
        )
        if match is not None:
            used.add(match)
            rows.append(
                {
                    "status": "matched",
                    **compare_exercise(p, _strip(done[match]), include_dose),
                }
            )
        else:
            rows.append(
                {
                    "status": "omitted",
                    "prescribed": _prescribed_view(p, include_dose),
                    "_p": p,
                }
            )
    # An omitted prescription and an added exercise with the same library movement
    # pattern are reported as a substitution; unknown patterns never pair.
    for row in rows:
        if row["status"] != "omitted" or not row["_p"]["_id"][1]:
            continue
        match = next(
            (
                i
                for i, a in enumerate(done)
                if i not in used and a["_id"][1] == row["_p"]["_id"][1]
            ),
            None,
        )
        if match is not None:
            used.add(match)
            row.update(
                status="substituted",
                movement_pattern=row["_p"]["_id"][1],
                **compare_exercise(row["_p"], _strip(done[match]), include_dose),
            )
    for row in rows:
        row.pop("_p", None)
    rows += [
        {"status": "added", "actual": _strip(a), "movement_pattern": a["_id"][1]}
        for i, a in enumerate(done)
        if i not in used
    ]
    result.pop("actual_exercises")  # every performed exercise appears in the rows below
    result["exercises"] = rows
    result["summary"] = {
        "matched": [
            r["prescribed"]["exercise_title"] for r in rows if r["status"] == "matched"
        ],
        "substitutions": [
            {
                "prescribed": r["prescribed"]["exercise_title"],
                "actual": r["actual"]["exercise_title"],
            }
            for r in rows
            if r["status"] == "substituted"
        ],
        "omitted": [
            r["prescribed"]["exercise_title"] for r in rows if r["status"] == "omitted"
        ],
        "added": [
            r["actual"]["exercise_title"] for r in rows if r["status"] == "added"
        ],
    }
    result["exercise_comparison"] = (
        "compared" if include_dose else "compared_exercise_list_only"
    )
    return result


def _strip(item):
    return {k: v for k, v in item.items() if k != "_id"}


# --------------------------------------------------------------------------
# Which planned lift a workout was
# --------------------------------------------------------------------------


def _norm(text):
    return " ".join(str(text or "").split()).casefold()


def _dated_title(title):
    """((month, day), name) from a published routine title, else (None, whole title)."""
    found = DATED_TITLE.match(title or "")
    if not found:
        return None, _norm(title)
    month = MONTHS.index(found.group(1).lower()) + 1
    return (month, int(found.group(2))), _norm(found.group(3))


def _summary(entry):
    return (entry.get("event") or {}).get("summary")


def _event_name(entry):
    """'Upper' from the event title 'PT - Upper – Thu, Jan 10'."""
    name = re.sub(r"^PT\s*-\s*", "", _summary(entry) or "")
    return _norm(re.sub(r"\s+–\s+\w{3}, \w{3} \d{1,2}$", "", name))


def _session_key(entry):
    # A revision can reuse a session ID for a different routine, so go by date and name.
    return entry["date"], _event_name(entry)


def _lifts(program, day):
    return [
        d
        for d in (program or {}).get("days", [])
        if d.get("date") == str(day) and d.get("kind") == "lift"
    ]


def _stored_title(program, entry):
    spec = program["routine_specs"].get(entry.get("session_id")) or {}
    return _norm(spec.get("title"))


def _names(program, entry, title):
    """Whether a workout title names this planned lift, ignoring any date in the title."""
    stored, (_, name) = _stored_title(program, entry), _dated_title(title)
    return bool(name) and (_norm(title) == stored or name == _event_name(entry))


def named_sessions(programs, workout, day):
    """Planned lifts near `day` whose routine this workout names, nearest first.

    Only plans approved before the workout started count. The routine title stored at
    publication decides. For plans without one, the date in the workout's title does,
    when that date had one lift or the names agree.
    """
    title = workout.get("notes")
    if workout.get("kind") != "lift" or not title:
        return []
    began = instant(workout["start_time"])
    known = [p for p in programs if p["approved_at"] <= began]
    planned_on, _ = _dated_title(title)
    exact, by_date = [], []
    offsets = sorted(range(-MOVED_DAYS, MOVED_DAYS + 1), key=lambda n: (abs(n), n))
    for date_ in (day + timedelta(days=n) for n in offsets):
        covering = [p for p in known if p["start"] <= date_ <= p["end"]]
        if not covering:
            continue
        program = max(covering, key=lambda p: p["approved_at"])
        lifts = _lifts(program, date_)
        for entry in lifts:
            stored = _stored_title(program, entry)
            if stored and stored == _norm(title):
                exact.append((program, entry))
            elif planned_on == (date_.month, date_.day) and (
                _names(program, entry, title) or (not stored and len(lifts) == 1)
            ):
                by_date.append((program, entry))
    return exact or by_date


def lift_matches(programs, by_day, zone):
    """Match each lift that names a planned routine to that session.

    Returns ({workout ref: (program, entry)}, {session key: (day done, workout ref)}).
    The plan for the workout's own day comes first, so opening an old copy of today's
    routine still counts as today's session. Then come sessions planned for other days,
    each going to the workout closest to its date.
    """
    matches, done, elsewhere = {}, {}, []
    for day, sessions in by_day.items():
        program, _ = effective_program(programs, day, zone)
        for s in sorted(sessions, key=lambda s: instant(s["start_time"])):
            named = named_sessions(programs, s, day)
            # A plan revised after the workout may have renamed the session it was.
            ids = {e["session_id"] for _, e in named if e["date"] == str(day)}
            lifts = [
                e
                for e in (_lifts(program, day) if s.get("kind") == "lift" else [])
                if _session_key(e) not in done
            ]
            today = next(
                (e for e in lifts if _names(program, e, s.get("notes"))), None
            ) or next((e for e in lifts if e["session_id"] in ids), None)
            if today:
                matches[s["evidence_ref"]] = program, today
                done[_session_key(today)] = day, s["evidence_ref"]
                continue
            for order, (source, entry) in enumerate(named):
                if entry["date"] != str(day):
                    gap = abs((date.fromisoformat(entry["date"]) - day).days)
                    elsewhere.append(
                        (gap, instant(s["start_time"]), order, day, s, source, entry)
                    )
    for *_, day, s, source, entry in sorted(elsewhere, key=lambda x: x[:3]):
        ref, key = s["evidence_ref"], _session_key(entry)
        if ref not in matches and key not in done:
            matches[ref] = source, entry
            done[key] = day, ref
    return matches, done


def rescheduled_to(programs, program, original, zone):
    """The date a revision moved this lift to, or None.

    A revision approved on or after the lift's day that adds one with the same name later
    that week, inside the dates the plan already covered, is a reschedule. Later moves are
    followed, and the last date must still be in the plan. Two same-named lifts planned
    together from the start are separate sessions.
    """
    planned, name = original["date"], _event_name(original)
    if not name:
        return None
    first = date.fromisoformat(planned)
    day_start = datetime.combine(first, time(), ZoneInfo(zone))
    revisions = sorted(
        (p for p in programs if p["program_id"] == program["program_id"]),
        key=lambda p: p["approved_at"],
    )

    def dates(p):
        return {
            d["date"]
            for d in p["days"]
            if d.get("kind") == "lift" and _event_name(d) == name
        }

    current = planned
    for old, new in pairwise(revisions):
        if new["approved_at"] < day_start or current not in dates(old):
            continue
        for added in sorted(dates(new) - dates(old)):
            on = date.fromisoformat(added)
            if 0 < (on - first).days < 7 and on <= old["end"]:
                current = added
                break
    if current == planned:
        return None
    final, _ = effective_program(programs, date.fromisoformat(current), zone)
    return current if final and current in dates(final) else None


# --------------------------------------------------------------------------
# Per-day comparison
# --------------------------------------------------------------------------


def actual_summary(session):
    return {
        "evidence_ref": session["evidence_ref"],
        "kind": session.get("kind"),
        "workout_type": session.get("workout_type"),
        "title": session.get("notes"),
        "start_time": session["start_time"],
        "end_time": session["end_time"],
        "duration_min": session.get("duration_min"),
        "sources": [s["source"] for s in session.get("sources", [])],
    }


def duration(planned, actual):
    p, a = planned.get("planned_duration_min"), actual.get("duration_min")
    if p is None or a is None:
        return {"planned_min": p, "actual_min": a, "comparison": "unknown"}
    return {
        "planned_min": p,
        "actual_min": round(a, 1),
        "delta_min": round(a - p, 1),
        "ratio": round(a / p, 2),
    }


def compare_days(
    programs, sessions, first_day, today, now, home_zone, routines=None, library=None
):
    library = library if library is not None else exercise_library.load()
    index = exercise_library.name_index(library)
    by_day = {}

    def zone_for(day):
        program, _ = effective_program(programs, day, home_zone)
        zones = {
            d.get("zone")
            for d in (program or {}).get("days", [])
            if d.get("date") == str(day) and d.get("zone")
        }
        return zones.pop() if len(zones) == 1 else home_zone

    for s in sessions:
        if instant(s["end_time"]) > now:
            continue
        day = _local_day(s["start_time"], home_zone)
        day = _local_day(s["start_time"], zone_for(day))
        by_day.setdefault(day, []).append(s)
    matches, done = lift_matches(programs, by_day, home_zone)

    def matched(program, planned, actual, moved_from=None):
        item = {
            "status": "matched",
            "planned": planned,
            "actual": actual_summary(actual),
            "duration": duration(planned, actual),
        }
        if moved_from:
            item["moved_from"] = moved_from
        if planned["kind"] == "lift":
            began = instant(actual["start_time"])
            # On its planned day, edits after the planned start already count as "after".
            if planned["start_time"] and not moved_from:
                began = min(began, instant(planned["start_time"]))
            prescription = lift_prescription(
                program, planned["session_id"], began, routines
            )
            item["lift"] = compare_lift(prescription, actual, library, index)
        return item

    result = []
    day = first_day
    while day <= today:
        program, superseded = effective_program(programs, day, home_zone)
        entries = [
            d for d in (program or {}).get("days", []) if d.get("date") == str(day)
        ]
        tracked, moved = [], []
        for d in entries:
            if d.get("kind") not in TRACKED_KINDS:
                continue
            done_on, ref = (
                done.get(_session_key(d), (None, None))
                if d["kind"] == "lift"
                else (None, None)
            )
            if done_on is None:
                tracked.append((d, planned_session(program, d)))
            elif done_on != day:
                moved.append(
                    {
                        "session_id": d.get("session_id"),
                        "title": _summary(d),
                        "done_on": str(done_on),
                        "ref": ref,
                    }
                )
        actual = sorted(by_day.get(day, []), key=lambda s: instant(s["start_time"]))
        row = {
            "date": str(day),
            "zone": zone_for(day),
            "partial_day": day == today,
            "approval_id": program["approval_id"] if program else None,
            "program_id": program["program_id"] if program else None,
            "program_status": "approved_program"
            if program
            else "no_approved_program_covers_date",
            "other_approvals_covering_date": superseded,
            "planned_non_training": [
                {
                    "session_id": d.get("session_id"),
                    "kind": d.get("kind"),
                    "title": (d.get("event") or {}).get("summary"),
                }
                for d in entries
                if d.get("kind") not in TRACKED_KINDS
            ],
            "sessions": [],
            "moved_sessions": moved,
            "other_activity": [],
        }
        pool = []
        for s in actual:
            if s["evidence_ref"] in matches:
                source, entry = matches[s["evidence_ref"]]
                planned_on = entry["date"] if entry["date"] != str(day) else None
                row["sessions"].append(
                    matched(source, planned_session(source, entry), s, planned_on)
                )
            elif s.get("kind") in TRACKED_KINDS:
                pool.append(s)
        row["other_activity"] = [
            actual_summary(s) for s in actual if s.get("kind") not in TRACKED_KINDS
        ]
        for entry, p in tracked:
            candidates = [s for s in pool if s["kind"] == p["kind"]]
            anchor = instant(p["start_time"]) if p["start_time"] else None
            best = (
                min(
                    candidates,
                    key=lambda s: (
                        abs((instant(s["start_time"]) - anchor).total_seconds())
                        if anchor
                        else 0
                    ),
                )
                if candidates
                else None
            )
            if best is None:
                end = (
                    instant(p["end_time"])
                    if p["end_time"]
                    else datetime.combine(
                        day + timedelta(days=1), time(), ZoneInfo(row["zone"])
                    )
                )
                pending = end > now
                later = (
                    rescheduled_to(programs, program, entry, home_zone)
                    if p["kind"] == "lift" and not pending
                    else None
                )
                if later:
                    moved.append(
                        {
                            "session_id": p["session_id"],
                            "title": p["title"],
                            "rescheduled_to": later,
                        }
                    )
                    continue
                row["sessions"].append(
                    {
                        "status": "pending" if pending else "unknown",
                        "reason": "scheduled; not finished yet"
                        if pending
                        else "scheduled; no synced workout (not evidence it was skipped)",
                        "planned": p,
                    }
                )
                continue
            pool.remove(best)
            row["sessions"].append(matched(program, p, best))
        for s in pool:
            item = {"status": "unplanned", "actual": actual_summary(s)}
            if s["kind"] == "lift":
                item["lift"] = {
                    "actual_exercises": working_sets(s),
                    "exercise_comparison": "not_applicable"
                    if s.get("sets")
                    else "unknown",
                }
            row["sessions"].append(item)
        result.append(row)
        day += timedelta(days=1)
    return result


def needed_routine_ids(programs, first_day, today):
    """Routines to read back: any approved lift a workout in the window could match."""
    first = str(first_day - timedelta(days=MOVED_DAYS))
    last = str(today + timedelta(days=MOVED_DAYS))
    return sorted(
        {
            p["routine_ids"][d["session_id"]]
            for p in programs
            for d in p["days"]
            if first <= d["date"] <= last
            and d.get("kind") == "lift"
            and d.get("session_id") in p["routine_ids"]
            and d["session_id"] not in p["routine_specs"]
        }
    )


def fetch_hevy_routines(ids):
    """Read-only GET of each referenced Hevy routine. Never writes."""
    from trainer.hevy_bridge import HEVY_BASE_URL, HevyBridge

    bridge, result = HevyBridge(), {}
    if not bridge.is_configured():
        return {rid: {"status": "not_configured"} for rid in ids}
    for rid in ids:
        try:
            resp = bridge._get(
                f"{HEVY_BASE_URL}/routines/{rid}", headers=bridge.headers, timeout=15
            )
            resp.raise_for_status()
            body = resp.json()
            routine = body.get("routine", body)
            if isinstance(routine, list):
                routine = routine[0] if routine else {}
            result[rid] = {"status": "ok", "routine": routine}
        except Exception:  # noqa: BLE001 - any fetch error becomes fetch_failed; never leaks credentials
            result[rid] = {"status": "fetch_failed"}
    return result


def adherence_summary(days):
    counts = {}
    for d in days:
        for s in d["sessions"]:
            key = (s.get("planned") or s.get("actual") or {}).get("kind", "other")
            bucket = counts.setdefault(
                key, {"matched": 0, "unknown": 0, "pending": 0, "unplanned": 0}
            )
            bucket[s["status"]] += 1
    flags = []
    for d in days:
        for s in d["sessions"]:
            if s["status"] == "unplanned":
                flags.append(
                    {
                        "date": d["date"],
                        "flag": "unplanned_" + s["actual"]["kind"],
                        "ref": s["actual"]["evidence_ref"],
                    }
                )
            if s["status"] == "unknown":
                flags.append(
                    {
                        "date": d["date"],
                        "flag": "no_synced_record",
                        "session_id": s["planned"]["session_id"],
                    }
                )
            if s.get("moved_from"):
                flags.append(
                    {
                        "date": d["date"],
                        "flag": "done_on_another_day",
                        "planned_date": s["moved_from"],
                        "session_id": s["planned"]["session_id"],
                    }
                )
            lift = s.get("lift") or {}
            summary = lift.get("summary") or {}
            for sub in summary.get("substitutions", []):
                flags.append({"date": d["date"], "flag": "substitution", **sub})
            if summary.get("omitted"):
                flags.append(
                    {
                        "date": d["date"],
                        "flag": "omitted_exercises",
                        "exercises": summary["omitted"],
                    }
                )
            if summary.get("added"):
                flags.append(
                    {
                        "date": d["date"],
                        "flag": "added_exercises",
                        "exercises": summary["added"],
                    }
                )
            ratio = (s.get("duration") or {}).get("ratio")
            if ratio is not None and (ratio >= 1.5 or ratio <= 0.5):
                flags.append(
                    {
                        "date": d["date"],
                        "flag": "duration_far_from_plan",
                        "planned_min": s["duration"]["planned_min"],
                        "actual_min": s["duration"]["actual_min"],
                    }
                )
    return {"by_kind": counts, "flags": flags}


ADHERENCE_LIMITATIONS = [
    "A scheduled session with no synced workout is unknown, not skipped.",
    "A lift that names a planned routine matches it up to 7 days either side; other workouts match by date.",
    "The approval in force on a date is the latest one approved before that local day ended.",
    "Lift prescriptions come only from structured Hevy routine data; Calendar prose is never parsed.",
    "A Hevy routine edited after the session may hold the values performed, so its loads are not compared.",
    "Substitutions pair an omitted and an added exercise with the same library movement pattern; "
    "they describe what happened, not whether it was appropriate.",
    "HealthKit-only lifts have no set detail; their exercise comparison is unknown.",
    "Run intensity is not assessed here; only occurrence and duration.",
]


# --------------------------------------------------------------------------
# Week-over-week progression
# --------------------------------------------------------------------------


def _better(a, b):
    """Heavier wins; at equal load (including bodyweight) more reps wins."""
    return ((a["weight_kg"] or 0), (a["reps"] or 0)) > (
        (b["weight_kg"] or 0),
        (b["reps"] or 0),
    )


def _change(previous, current):
    if previous is None:
        return "first_week_in_window"
    pw, cw = previous["weight_kg"] or 0, current["weight_kg"] or 0
    pr, cr = previous["reps"] or 0, current["reps"] or 0
    if cw > pw and cr >= pr or cw == pw and cr > pr:
        return "progressed"
    if cw == pw and cr == pr:
        return "same"
    if cw < pw and cr <= pr or cw == pw and cr < pr:
        return "regressed"
    return "mixed"  # heavier for fewer reps or lighter for more: not ranked


def progression(sessions, first_week, home_zone, library=None):
    library = library if library is not None else exercise_library.load()
    index = exercise_library.name_index(library)
    exercises = {}
    for s in sessions:
        if s.get("kind") != "lift":
            continue
        local = _local_day(s["start_time"], home_zone)
        week = local - timedelta(days=local.weekday())
        if week < first_week:
            continue
        for row in s.get("sets") or []:
            if (
                str(row.get("set_type") or "normal").lower() == "warmup"
                or row.get("reps") is None
            ):
                continue
            title = row.get("exercise_title") or "Untitled exercise"
            key = exercise_library.resolve(title, index=index) or "title:" + " ".join(
                exercise_library.exercise_name(title)
            )
            item = exercises.setdefault(
                key,
                {
                    "exercise_key": key,
                    "titles": set(),
                    "movement_pattern": library.get(key, {}).get("movement_pattern"),
                    "weeks": {},
                },
            )
            item["titles"].add(title)
            bucket = item["weeks"].setdefault(
                week,
                {
                    "week_start": str(week),
                    "working_sets": 0,
                    "sessions": set(),
                    "best": None,
                },
            )
            bucket["working_sets"] += 1
            bucket["sessions"].add(s["evidence_ref"])
            candidate = {
                "weight_kg": row.get("weight_kg"),
                "weight_lb": lb(row.get("weight_kg")),
                "reps": row.get("reps"),
                "date": str(local),
                "evidence_ref": s["evidence_ref"],
            }
            if bucket["best"] is None or _better(candidate, bucket["best"]):
                bucket["best"] = candidate
    result = []
    for item in exercises.values():
        weeks, previous = [], None
        for week in sorted(item["weeks"]):
            b = item["weeks"][week]
            weeks.append(
                {
                    "week_start": b["week_start"],
                    "best_working_set": b["best"],
                    "working_sets": b["working_sets"],
                    "sessions": len(b["sessions"]),
                    "change_vs_previous_week_performed": _change(previous, b["best"]),
                }
            )
            previous = b["best"]
        changes = [w["change_vs_previous_week_performed"] for w in weeks[1:]]
        if not changes:
            trend = "single_week"
        elif len(changes) >= 2 and all(
            c in ("same", "regressed") for c in changes[-2:]
        ):
            trend = "stalled_last_3_weeks_performed"
        else:
            trend = {
                "progressed": "progressed_last_week_performed",
                "same": "same_as_previous",
                "regressed": "regressed_last_week_performed",
                "mixed": "mixed",
            }[changes[-1]]
        result.append(
            {
                "exercise_key": item["exercise_key"],
                "titles": sorted(item["titles"]),
                "movement_pattern": item["movement_pattern"],
                "weeks": weeks,
                "trend": trend,
            }
        )
    return sorted(result, key=lambda r: (r["movement_pattern"] or "~", r["titles"][0]))


PROGRESSION_LIMITATIONS = [
    "Best working set = heaviest non-warmup set with reps, ties broken by reps; not an estimated 1RM.",
    "Weeks run Monday-Sunday in the athlete's home time zone; a week without the exercise is skipped, not zero.",
    "Titles are grouped by exact library identity; equipment variants are never merged.",
    "Heavier-for-fewer-reps (or the reverse) is reported as mixed rather than ranked.",
    "HealthKit-only lifts have no sets and do not appear.",
    "Stalls and progress are descriptive prompts for review, not automatic prescription changes.",
]


# --------------------------------------------------------------------------
# Query hook (called from trainer_queries inside its read-only transaction)
# --------------------------------------------------------------------------


def run(
    c, resource, athlete, zone, start, now, today, external=False, fetch_routines=None
):
    """Return (data, record_refs, tables, truncated, window)."""
    from trainer.trainer_core import LIFT_SOURCES, is_lift_source
    from trainer.trainer_metrics import group_workouts
    from trainer.trainer_queries import SET_COLUMNS, WORKOUT_COLUMNS

    if resource == "progression":
        start_day = start.date() - timedelta(days=start.date().weekday())
        start = datetime.combine(start_day, time(), ZoneInfo(zone))
    # A session planned at the start of the window may have been done days earlier.
    since = start - timedelta(days=MOVED_DAYS) if resource == "adherence" else start
    c.execute(
        f"""SELECT {WORKOUT_COLUMNS} FROM workout WHERE athlete_id=%s
        AND start_time>=%s AND end_time<=%s ORDER BY start_time DESC LIMIT 1001""",
        (athlete, since, now),
    )
    rows = [dict(x) for x in c.fetchall()]
    truncated = len(rows) > 1000
    rows = rows[:1000]
    ids = [w["external_id"] for w in rows if is_lift_source(w["source"])]
    sets = []
    if ids:
        c.execute(
            f"""SELECT {SET_COLUMNS} FROM lift_set WHERE athlete_id=%s AND source=ANY(%s)
            AND workout_external_id=ANY(%s) ORDER BY performed_at DESC,external_id LIMIT 20001""",
            (athlete, list(LIFT_SOURCES), ids),
        )
        sets = [dict(x) for x in c.fetchall()]
        truncated = truncated or len(sets) > 20000
        sets = sets[:20000]
    sessions = group_workouts(rows, sets)
    tables = ["workout", "lift_set"]
    if resource == "progression":
        data = {
            "version": VERSION,
            "basis": "best_working_set_by_week",
            "exercises": progression(sessions, start_day, zone),
            "limitations": PROGRESSION_LIMITATIONS,
        }
        refs = sorted(
            {
                s["evidence_ref"]
                for s in sessions
                if s.get("kind") == "lift" and s.get("sets")
            }
        )
        window = {
            "start": start.isoformat(),
            "end": now.isoformat(),
            "week_start_day": "Monday",
        }
        return data, refs, tables, truncated, window
    state = state_store.approved_programs(c, athlete)
    programs, undated = programs_from_state(state.get("weeks"), state.get("history"))
    first_day = start.date()
    routines = None
    if external:
        wanted = needed_routine_ids(programs, first_day, today)
        routines = (fetch_routines or fetch_hevy_routines)(wanted) if wanted else {}
    days = compare_days(programs, sessions, first_day, today, now, zone, routines)
    used = sorted({d["approval_id"] for d in days if d["approval_id"]})
    data = {
        "version": VERSION,
        "days": days,
        "summary": adherence_summary(days),
        "approvals_used": used,
        "undated_approvals_ignored": undated,
        "hevy_routine_readback": None
        if routines is None
        else {rid: r.get("status") for rid, r in routines.items()},
        "limitations": ADHERENCE_LIMITATIONS,
    }
    refs = ["approval:" + a for a in used]
    refs += sorted(
        {
            s["actual"]["evidence_ref"]
            for d in days
            for s in d["sessions"]
            if s.get("actual")
        }
    )
    if routines:
        refs += ["hevy_routine:" + rid for rid in sorted(routines)]
    tables += [
        "bot_state.approved_coaching_weeks",
        "bot_state.approved_program_history_v1",
    ]
    if routines is not None:
        tables.append("hevy_api.routines (read-only)")
    window = {
        "start": start.isoformat(),
        "end": now.isoformat(),
        "first_date": str(first_day),
        "last_date": str(today),
        "includes_partial_today": True,
    }
    return data, refs, tables, truncated, window
