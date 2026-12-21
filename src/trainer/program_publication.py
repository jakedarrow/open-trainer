"""One plan file for an approved program: Calendar + Hevy routines + Watch runs.

`build_plan` turns a private plan file into the coaching_publication manifest. It
carries the current program's remaining sessions, Calendar event IDs, Hevy routine
IDs and Watch run IDs forward automatically, and validates everything (exercise
library titles, Hevy template IDs, Watch contract) before any write.

Calendar is still written by the coaching agent through its connected Calendar
tool (stage -> claim -> verify -> commit in coaching_publication); Python never
calls Google Calendar. Hevy routines are written here, idempotently: intent is
recorded in the publication ledger before each write, routine IDs are reused on
retry and revision, and every write is read back. `finalize_plan` commits the
Calendar readback and attaches the Hevy IDs and typed Watch document to the new
approval in the same transaction, producing one receipt.

No coaching decisions are made here; the plan file is the approved prescription.
"""

import copy
from datetime import date, datetime, time, timedelta
import uuid
from zoneinfo import ZoneInfo

from trainer import exercise_library
from trainer.coaching_publication import (
    KEY,
    PublicationError,
    aware,
    canonical_event,
    completion_tracked,
    current_approval,
    description_is_html,
    finalize,
    keep_opt_outs,
    validate_manifest,
)
from trainer.running_workout_delivery import (
    MAX_RUNS,
    MAX_WINDOW_DAYS,
    RunningPlanError,
    validate_alert,
    validate_document,
    validate_pace_limit,
    validate_pacer,
)
from trainer.trainer_metrics import digest

DESTINATIONS = ("calendar", "hevy", "watch")
# Hevy converts with 2.20462 lb/kg, not the exact 1/0.45359237, and stores the
# kg value unrounded: 15 lb typed in the app is stored as 15 / 2.20462. Sending
# the same unrounded value makes Hevy show the pounds the plan prescribes.
HEVY_LB_PER_KG = 2.20462
# Readback slack, in kg, for any rounding Hevy applies to a stored weight.
HEVY_WEIGHT_TOLERANCE_KG = 0.05
SET_TYPES = {"normal", "warmup", "dropset", "failure"}
WATCH_FIELDS = (
    "title",
    "scheduled_at",
    "location",
    "warmup_seconds",
    "cooldown_seconds",
    "warmup_alert",
    "cooldown_alert",
    "instructions",
    "condition",
    "intervals",
    "pacer",
)
WATCH_DEFAULTS = (
    "location",
    "warmup_seconds",
    "cooldown_seconds",
    "warmup_alert",
    "cooldown_alert",
    "instructions",
    "condition",
    "work_pace_limit",
    "work_alert",
    "recovery_alert",
)
HEVY_BASE_URL = "https://api.hevyapp.com/v1"


class PlanError(PublicationError):
    """Every problem found in a plan file, reported together."""

    def __init__(self, problems):
        super().__init__("invalid_publication_plan")
        self.problems = list(problems)


# --------------------------------------------------------------------------- Calendar


def expand_event(raw, zone):
    """Accept a full Calendar event, or the shorthand date + start_time/end_time (or all_day)."""
    e = copy.deepcopy(raw)
    day, all_day = e.pop("date", None), e.pop("all_day", False)
    start_time, end_time, end_date = (
        e.pop("start_time", None),
        e.pop("end_time", None),
        e.pop("end_date", None),
    )
    if day is not None:
        if "start" in e or "end" in e:
            raise ValueError("event_boundaries_given_twice")
        first = date.fromisoformat(day)
        if all_day:
            if start_time or end_time:
                raise ValueError("all_day_event_with_times")
            e["start"] = {"date": str(first)}
            e["end"] = {
                "date": str(
                    date.fromisoformat(end_date)
                    if end_date
                    else first + timedelta(days=1)
                )
            }
        else:
            tz = ZoneInfo(zone)
            for key, value in (("start", start_time), ("end", end_time)):
                moment = datetime.combine(first, time.fromisoformat(value), tz)
                e[key] = {"dateTime": moment.isoformat(), "timeZone": zone}
    elif all_day or start_time or end_time or end_date:
        raise ValueError("event_shorthand_requires_date")
    e.setdefault("visibility", "private")
    e.setdefault("transparency", "transparent" if "date" in e["start"] else "opaque")
    return e


def session_window(session):
    """(first local date, last local date) a manifest session occupies."""
    e = canonical_event(session["event"])
    if e["start"][0] == "date":
        return date.fromisoformat(e["start"][1]), date.fromisoformat(
            e["end"][1]
        ) - timedelta(days=1)
    zone = ZoneInfo(session["zone"])
    return (
        aware(session["event"]["start"]["dateTime"]).astimezone(zone).date(),
        aware(session["event"]["end"]["dateTime"]).astimezone(zone).date(),
    )


def session_is_remaining(session, now):
    """Same rule stage() uses: the session has not ended yet."""
    end = canonical_event(session["event"])["end"]
    if end[0] == "time":
        return aware(end[1]) > now
    return date.fromisoformat(end[1]) > now.astimezone(ZoneInfo(session["zone"])).date()


def carried_session(day):
    s = {
        k: copy.deepcopy(v)
        for k, v in day.items()
        # A committed day's verified hash supersedes any expected hash it was staged with.
        if k not in ("verified_event_hash", "expected_event_hash", "date")
    }
    s["adopt_existing"] = True
    return s


# --------------------------------------------------------------------------- Hevy routine specs


def template_index(catalog):
    """Hevy exercise_templates -> normalized title -> ids, plus id -> title."""
    by_name, by_id = {}, {}
    for t in catalog or ():
        by_name.setdefault(
            exercise_library.exercise_name(t.get("title", "")), []
        ).append(t["id"])
        by_id[t["id"]] = t.get("title", "")
    return by_name, by_id


def _int(value, low, high):
    return type(value) is int and low <= value <= high


def hevy_sets(ex, where, problems):
    defaults = {
        k: ex[k]
        for k in (
            "reps",
            "rep_range",
            "weight_lb",
            "duration_seconds",
            "distance_meters",
        )
        if k in ex
    }
    count = ex.get("sets")
    if _int(count, 1, 20):
        rows = [dict(defaults) for _ in range(count)]
    elif (
        isinstance(count, list)
        and 1 <= len(count) <= 20
        and all(isinstance(r, dict) for r in count)
    ):
        rows = [{**defaults, **r} for r in count]
    else:
        problems.append(f"invalid_set_count:{where}")
        return []
    result = []
    for row in rows:
        unknown = set(row) - {
            "reps",
            "rep_range",
            "weight_lb",
            "duration_seconds",
            "distance_meters",
            "type",
        }
        reps, rng, lb = row.get("reps"), row.get("rep_range"), row.get("weight_lb")
        dur, dist, kind = (
            row.get("duration_seconds"),
            row.get("distance_meters"),
            row.get("type", "normal"),
        )
        ok = (
            not unknown
            and kind in SET_TYPES
            and (reps is None or _int(reps, 1, 100))
            and (
                rng is None
                or (
                    isinstance(rng, list)
                    and len(rng) == 2
                    and all(_int(n, 1, 100) for n in rng)
                    and rng[0] <= rng[1]
                )
            )
            and not (reps is not None and rng is not None)
            and (lb is None or (type(lb) in (int, float) and 0 <= lb <= 2000))
            and (dur is None or _int(dur, 1, 7200))
            and (dist is None or (type(dist) in (int, float) and 0 < dist <= 100000))
            and any(v is not None for v in (reps, rng, dur, dist))
        )
        if not ok:
            problems.append(f"invalid_sets:{where}")
            return []
        s = dict(
            type=kind,
            weight_kg=hevy_weight_kg(lb) if lb else None,
            reps=reps,
            distance_meters=dist,
            duration_seconds=dur,
        )
        if rng:
            s["rep_range"] = {"start": rng[0], "end": rng[1]}
        result.append(s)
    return result


def hevy_weight_kg(lb):
    """Pounds as the kg value Hevy itself stores for them, so Hevy shows exactly `lb`."""
    return lb / HEVY_LB_PER_KG


def hevy_routine_payload(sid, spec, library, index, templates, problems):
    """Resolve a routine spec into the Hevy REST payload. Titles go through the exercise library."""
    where = f"{sid}"
    if not isinstance(spec, dict) or set(spec) - {"title", "notes", "exercises"}:
        problems.append(f"invalid_hevy_routine:{where}")
        return None
    title, notes, exercises = (
        spec.get("title"),
        spec.get("notes", ""),
        spec.get("exercises"),
    )
    if (
        not isinstance(title, str)
        or not 1 <= len(title.strip()) <= 200
        or not isinstance(notes, str)
    ):
        problems.append(f"invalid_hevy_routine:{where}")
        return None
    if notes.strip():
        # Hevy saves the routine but drops its routine-level note.
        problems.append(
            f"hevy_routine_notes_not_kept:{where}: Hevy drops routine-level notes;"
            " put this text in an exercise's notes"
        )
    if not isinstance(exercises, list) or not 1 <= len(exercises) <= 30:
        problems.append(f"invalid_hevy_exercises:{where}")
        return None
    by_name, by_id = templates
    supersets, out = {}, []
    allowed = {
        "title",
        "template_id",
        "sets",
        "reps",
        "rep_range",
        "weight_lb",
        "duration_seconds",
        "distance_meters",
        "rest_seconds",
        "superset",
        "notes",
    }
    for n, ex in enumerate(exercises, 1):
        if (
            not isinstance(ex, dict)
            or set(ex) - allowed
            or not isinstance(ex.get("title"), str)
        ):
            problems.append(f"invalid_hevy_exercise:{where}#{n}")
            continue
        at = f"{where}#{n} {ex['title']}"
        key = exercise_library.resolve(ex["title"], index=index)
        if not key:
            problems.append(f"not_in_library:{at}")
            continue
        hevy_name = library[key]["hevy_name"]
        pinned = ex.get("template_id")
        if pinned is not None:
            if pinned not in by_id:
                problems.append(f"hevy_template_unknown:{at}")
                continue
            if exercise_library.exercise_name(
                by_id[pinned]
            ) != exercise_library.exercise_name(hevy_name):
                problems.append(f"hevy_template_title_mismatch:{at}")
                continue
            template = pinned
        else:
            ids = by_name.get(exercise_library.exercise_name(hevy_name), [])
            if len(ids) != 1:
                problems.append(
                    f"hevy_template_{'missing' if not ids else 'ambiguous'}:{at}"
                )
                continue
            template = ids[0]
        rest = ex.get("rest_seconds")
        if not _int(rest, 0, 900):
            problems.append(f"invalid_rest_seconds:{at}")
            continue
        if not isinstance(ex.get("notes", ""), str):
            problems.append(f"invalid_notes:{at}")
            continue
        label = ex.get("superset")
        if label is not None and type(label) not in (str, int):
            problems.append(f"invalid_superset:{at}")
            continue
        if label is not None:
            supersets.setdefault(label, len(supersets))
        sets = hevy_sets(ex, at, problems)
        if not sets:
            continue
        out.append(
            dict(
                exercise_template_id=template,
                superset_id=None if label is None else supersets[label],
                rest_seconds=rest,
                notes=ex.get("notes", ""),
                sets=sets,
            )
        )
    if len(out) != len(exercises):
        return None
    return dict(title=title.strip(), notes="", exercises=out)


def routine_mismatches(payload, readback, folder_id=None):
    """Compare a Hevy readback with what was written. Only prescribed fields are owned.

    Routine-level notes are not compared: Hevy doesn't keep them. Exercise notes are.
    """
    problems = []
    if (readback.get("title") or "").strip() != payload["title"]:
        problems.append("title")
    if folder_id is not None and readback.get("folder_id") != folder_id:
        problems.append("folder_id")
    got = readback.get("exercises") or []
    if len(got) != len(payload["exercises"]):
        return problems + ["exercise_count"]
    for n, (want, have) in enumerate(zip(payload["exercises"], got, strict=True), 1):
        for k in ("exercise_template_id", "superset_id", "rest_seconds"):
            if have.get(k) != want[k]:
                problems.append(f"exercise{n}.{k}")
        if (have.get("notes") or "").strip() != (want["notes"] or "").strip():
            problems.append(f"exercise{n}.notes")
        sets = have.get("sets") or []
        if len(sets) != len(want["sets"]):
            problems.append(f"exercise{n}.set_count")
            continue
        for m, (ws, hs) in enumerate(zip(want["sets"], sets, strict=True), 1):
            for k in ("type", "reps", "duration_seconds", "distance_meters"):
                if ws.get(k) is not None and hs.get(k) != ws[k]:
                    problems.append(f"exercise{n}.set{m}.{k}")
            if ws.get("weight_kg") is not None and (
                hs.get("weight_kg") is None
                or abs(hs["weight_kg"] - ws["weight_kg"]) > HEVY_WEIGHT_TOLERANCE_KG
            ):
                problems.append(f"exercise{n}.set{m}.weight_kg")
            if (
                ws.get("rep_range")
                and {k: (hs.get("rep_range") or {}).get(k) for k in ("start", "end")}
                != ws["rep_range"]
            ):
                problems.append(f"exercise{n}.set{m}.rep_range")
    return problems


SPEC_SET_KEYS = (
    "type",
    "weight_kg",
    "reps",
    "rep_range",
    "duration_seconds",
    "distance_meters",
)


def routine_snapshot(routine):
    """Prescription as written, in Hevy API format. Hevy later overwrites a routine with performed values."""
    return [
        dict(
            exercise_template_id=e.get("exercise_template_id"),
            title=e.get("title"),
            superset_id=e.get("superset_id"),
            rest_seconds=e.get("rest_seconds"),
            notes=e.get("notes") or "",
            sets=[{k: st.get(k) for k in SPEC_SET_KEYS} for st in e.get("sets") or []],
        )
        for e in routine.get("exercises") or []
    ]


# --------------------------------------------------------------------------- Watch runs


def watch_run_id(athlete, session_id):
    """Stable ID for a dated run across revisions (the convention used since Nov 22)."""
    return str(
        uuid.uuid5(uuid.NAMESPACE_URL, f"personaltrainer/{athlete}/{session_id}")
    )


def prior_watch_runs(approval, athlete):
    """session_id -> workout from an approval's Watch document."""
    doc = (approval.get("implementation_state") or {}).get(
        "watch_running_workouts"
    ) or {}
    rows = {w.get("id"): w for w in doc.get("workouts") or [] if isinstance(w, dict)}
    mapped = {
        sid: rows[wid]
        for sid, wid in (doc.get("sessions") or {}).items()
        if wid in rows
    }
    claimed = {w["id"] for w in mapped.values()}
    days = [
        d
        for d in approval.get("plan", {}).get("days", [])
        if d.get("session_id") and d["session_id"] not in mapped
    ]
    for d in days:
        wid = watch_run_id(athlete, d["session_id"])
        if wid in rows and wid not in claimed:
            mapped[d["session_id"]] = rows[wid]
            claimed.add(wid)
    for (
        d
    ) in days:  # Older documents: a run session and a workout on the same local date.
        if d["session_id"] in mapped or d.get("kind") != "run":
            continue
        same = [
            w
            for w in rows.values()
            if w["id"] not in claimed and _local_date(w) == d.get("date")
        ]
        if len(same) == 1:
            mapped[d["session_id"]] = same[0]
            claimed.add(same[0]["id"])
    return mapped


def _local_date(workout):
    try:
        return str(
            datetime.fromisoformat(workout["scheduled_at"])
            .astimezone(ZoneInfo(workout["timezone"]))
            .date()
        )
    except (KeyError, TypeError, ValueError):
        return None


def watch_workout(session, spec, defaults, workout_id):
    merged = {
        k: v
        for k, v in defaults.items()
        if k not in ("work_pace_limit", "work_alert", "recovery_alert")
    }
    merged.update(spec)
    if set(spec) - set(WATCH_FIELDS):
        raise ValueError("unknown_watch_field")
    scheduled = merged.get("scheduled_at")
    if not scheduled:
        start = session["event"]["start"]
        if "dateTime" not in start:
            raise ValueError("all_day_run_needs_scheduled_at")
        scheduled = (
            aware(start["dateTime"]).astimezone(ZoneInfo(session["zone"])).isoformat()
        )
    title = merged.get("title") or session["event"]["summary"]
    if title.startswith("PT - "):
        title = title[5:]
    if merged.get("pacer") is not None:
        out = dict(
            id=workout_id,
            title=title,
            scheduled_at=scheduled,
            timezone=session["zone"],
            warmup_seconds=0,
            cooldown_seconds=0,
            instructions=merged["instructions"],
            condition=merged["condition"],
            intervals=[],
            pacer=dict(merged["pacer"]),
        )
        if merged.get("location") is not None:
            out["location"] = merged["location"]
        return out

    pace = defaults.get("work_pace_limit")
    default_work_alert = defaults.get("work_alert")
    default_recovery_alert = defaults.get("recovery_alert")
    intervals = []
    for iv in merged["intervals"]:
        iv = dict(iv)
        if "work_pace_limit" not in iv and "work_alert" not in iv and pace:
            iv["work_pace_limit"] = dict(pace)
        if "work_alert" not in iv and default_work_alert:
            iv["work_alert"] = dict(default_work_alert)
        if (
            "recovery_alert" not in iv
            and default_recovery_alert
            and iv.get("recovery_seconds", 0) > 0
        ):
            iv["recovery_alert"] = dict(default_recovery_alert)
        for opt in ("work_pace_limit", "work_alert", "recovery_alert"):
            if iv.get(opt) is None:
                iv.pop(opt, None)
        intervals.append(iv)
    out = dict(
        id=workout_id,
        title=title,
        scheduled_at=scheduled,
        timezone=session["zone"],
        warmup_seconds=merged["warmup_seconds"],
        cooldown_seconds=merged["cooldown_seconds"],
        instructions=merged["instructions"],
        condition=merged["condition"],
        intervals=intervals,
    )
    if merged.get("location") is not None:
        out["location"] = merged["location"]
    for step_alert in ("warmup_alert", "cooldown_alert"):
        if merged.get(step_alert) is not None:
            out[step_alert] = dict(merged[step_alert])
    return out


def check_watch_document(doc, target_start, target_end):
    approval = {
        "approval_id": doc["approval_id"],
        "plan": {"target_start": target_start, "target_end": target_end},
    }
    validate_document(doc, approval)


# --------------------------------------------------------------------------- Plan -> manifest


def reusable_from_abandoned(state, program_id, active_approval_id):
    """Routine and event IDs an abandoned save of this program already created.

    Only saves abandoned while the current program was active count, so a later commit
    never inherits them. Returns (session_id -> routine_id, session_id -> verified
    receipt, the ready Hevy folder of the latest such save or None).
    """
    routines, events, folder = {}, {}, None
    for record in state.get(KEY, {}).get("abandoned") or []:
        if (
            record.get("program_id") != program_id
            or record.get("active_approval_id") != active_approval_id
        ):
            continue
        written = record.get("written") or {}
        if (written.get("hevy_folder") or {}).get("folder_id"):
            folder = written["hevy_folder"]
        for r in written.get("hevy") or []:
            if r.get("routine_id"):
                routines[r["session_id"]] = r["routine_id"]
        for r in written.get("calendar") or []:
            if r.get("state") == "verified" and r.get("event_id"):
                events[r["session_id"]] = r
    return routines, events, folder


def needs_hevy_catalog(plan):
    return any(
        isinstance(s, dict) and s.get("hevy_routine")
        for s in plan.get("sessions") or []
    )


def build_plan(state, plan, athlete, now, catalog=None, library=None):
    """Validate a plan file against the current state and return (manifest, report).

    Raises PlanError listing every problem. Never writes anything.
    """
    try:
        return _build_plan(state, plan, athlete, now, catalog, library)
    except PlanError:
        raise
    except (KeyError, TypeError, AttributeError, ValueError) as exc:
        raise PlanError(
            [f"invalid_plan_structure:{type(exc).__name__}:{exc}"[:300]]
        ) from exc


def _build_plan(state, plan, athlete, now, catalog, library):
    problems, warnings = [], []
    if not isinstance(plan, dict) or plan.get("version") != 1:
        raise PlanError(["unsupported_plan_version"])
    destinations = plan.get("destinations")
    if (
        not isinstance(destinations, list)
        or "calendar" not in destinations
        or set(destinations) - set(DESTINATIONS)
    ):
        raise PlanError(["destinations_must_list_calendar_and_optionally_hevy_watch"])
    zone_default, calendar_default = (
        plan.get("zone"),
        plan.get("calendar_id", "primary"),
    )
    start, end = (
        date.fromisoformat(plan["target_start"]),
        date.fromisoformat(plan["target_end"]),
    )
    sessions = plan["sessions"]
    if not isinstance(sessions, list) or not sessions:
        raise PlanError(["invalid_sessions"])

    active = current_approval(state) or {}
    prior_days = {
        d["session_id"]: d
        for d in active.get("plan", {}).get("days", [])
        if d.get("session_id")
    }
    same_program = active.get("program_id") == plan["program_id"]
    prior_impl = active.get("implementation_state") or {}
    prior_hevy = prior_impl.get("hevy_routines") or {}
    prior_routines = prior_hevy.get("routines") or {}
    prior_runs = prior_watch_runs(active, athlete)
    reused_routines, reused_events, reused_folder = reusable_from_abandoned(
        state, plan["program_id"], active.get("approval_id")
    )

    # 1. Calendar sessions from the plan, bound to the prior program's event IDs.
    manifest_sessions, specs, origins = [], {}, {}
    for raw in sessions:
        sid = raw.get("session_id") if isinstance(raw, dict) else None
        if not sid or sid in origins:
            problems.append(f"invalid_or_duplicate_session_id:{sid}")
            continue
        s = {
            k: copy.deepcopy(v)
            for k, v in raw.items()
            if k not in ("hevy_routine", "watch_run")
        }
        specs[sid] = {k: raw[k] for k in ("hevy_routine", "watch_run") if k in raw}
        s.setdefault("zone", zone_default)
        s.setdefault("calendar_id", calendar_default)
        try:
            s["event"] = expand_event(raw["event"], s["zone"])
        except (KeyError, TypeError, ValueError) as exc:
            problems.append(f"invalid_calendar_event:{sid}:{exc}")
            continue
        if description_is_html(s["event"].get("description")):
            # Plain text with real newlines; see "Event descriptions" in the doc.
            problems.append(f"calendar_description_html:{sid}")
            continue
        prior = prior_days.get(sid)
        if prior and prior.get("event_id"):
            if s.get("event_id") not in (None, prior["event_id"]):
                problems.append(f"calendar_binding_changed:{sid}")
                continue
            s["event_id"] = prior["event_id"]
            s.setdefault("adopt_existing", True)
            if prior.get("calendar_id", "primary") != s["calendar_id"]:
                problems.append(f"calendar_binding_changed:{sid}")
                continue
        elif (
            not s.get("event_id")
            and sid in reused_events
            and reused_events[sid].get("calendar_id", "primary") == s["calendar_id"]
        ):
            # An abandoned save already created this event: update it, don't add a second.
            s["event_id"] = reused_events[sid]["event_id"]
            s["adopt_existing"] = True
            s.setdefault("expected_event_hash", reused_events[sid].get("event_hash"))
            warnings.append(f"reusing_abandoned_calendar_event:{sid}")
        manifest_sessions.append(s)
        origins[sid] = "planned"

    # 2. Carry the current program's sessions automatically (stage() refuses to drop them).
    carried = []
    for sid, day in prior_days.items():
        if sid in origins:
            continue
        if same_program:
            keep = True
        else:
            first, last = session_window(day)
            keep = start <= first and last <= end
            if not keep and session_is_remaining(day, now):
                problems.append(f"remaining_session_outside_program:{sid}")
                continue
        if keep:
            manifest_sessions.append(carried_session(day))
            origins[sid] = "carried"
            carried.append(sid)

    def sort_key(s):
        try:
            return (str(session_window(s)[0]), canonical_event(s["event"])["start"][1])
        except Exception:  # noqa: BLE001 - an unsortable session sorts first instead of failing
            return ("", "")

    manifest_sessions.sort(key=sort_key)
    warnings += [
        f"tracking_opt_out_kept:{sid}"
        for sid in keep_opt_outs(manifest_sessions, active)
    ]

    manifest = dict(
        version=1,
        athlete_id=plan["athlete_id"],
        program_id=plan["program_id"],
        revision=plan["revision"],
        title=plan["title"],
        target_start=plan["target_start"],
        target_end=plan["target_end"],
        approval_source=plan["approval_source"],
        source_approval_id=plan["source_approval_id"],
        source_macrocycle=plan["source_macrocycle"],
        sessions=manifest_sessions,
    )
    by_sid = {s["session_id"]: s for s in manifest_sessions}

    # 3. Hevy routines: write new specs (reusing prior routine IDs), carry the rest.
    library = exercise_library.load() if library is None else library
    index = exercise_library.name_index(library)
    templates = template_index(catalog)
    hevy_cfg = plan.get("hevy") or {}
    if set(hevy_cfg) - {"folder_title"}:
        problems.append("invalid_hevy_settings")
    routines = {}
    for sid in by_sid:
        spec = specs.get(sid, {})
        if "hevy_routine" in spec:
            if spec["hevy_routine"] is None:
                continue  # explicitly no routine for this session
            if "hevy" not in destinations:
                problems.append(f"hevy_not_requested:{sid}")
                continue
            if by_sid[sid]["kind"] != "lift":
                problems.append(f"hevy_routine_on_non_lift:{sid}")
                continue
            if catalog is None:
                problems.append("hevy_template_catalog_required")
                continue
            payload = hevy_routine_payload(
                sid, spec["hevy_routine"], library, index, templates, problems
            )
            if payload:
                prior_id = prior_routines.get(sid)
                if not prior_id and reused_routines.get(sid):
                    # An abandoned save already created it: update it, don't duplicate it.
                    prior_id = reused_routines[sid]
                    warnings.append(f"reusing_abandoned_hevy_routine:{sid}")
                routines[sid] = dict(
                    action="write",
                    prior_routine_id=prior_id,
                    payload=payload,
                    payload_hash=digest(payload),
                )
        elif prior_routines.get(sid):
            routines[sid] = dict(action="carry", routine_id=prior_routines[sid])
            prior_spec = (prior_hevy.get("routine_specs") or {}).get(sid)
            if prior_spec:
                routines[sid]["spec"] = copy.deepcopy(prior_spec)
    folder_title = hevy_cfg.get("folder_title")
    if folder_title is not None and (
        not isinstance(folder_title, str) or not folder_title.strip()
    ):
        problems.append("invalid_hevy_folder_title")
    folder_id = prior_hevy.get("folder_id")
    if (
        reused_folder
        and isinstance(folder_title, str)
        and any(
            sid in reused_routines and sid not in prior_routines for sid in routines
        )
        and (reused_folder.get("title") or "").strip() == folder_title.strip()
    ):
        folder_id = reused_folder["folder_id"]

    # 4. Watch runs: one typed document for the whole program window.
    watch_cfg = plan.get("watch") or {}
    defaults = watch_cfg.get("defaults") or {}
    if set(watch_cfg) - {"defaults"} or set(defaults) - set(WATCH_DEFAULTS):
        problems.append("invalid_watch_settings")
    if "work_pace_limit" in defaults:
        try:
            validate_pace_limit(defaults["work_pace_limit"])
        except ValueError:
            problems.append("invalid_pace_limit:defaults")
    default_loc = defaults.get("location", "outdoor")
    for key in ("work_alert", "recovery_alert", "warmup_alert", "cooldown_alert"):
        if defaults.get(key) is not None:
            try:
                validate_alert(defaults[key], location=default_loc)
            except ValueError:
                problems.append(f"invalid_{key}:defaults")
    workouts, watch_sessions, watch_origins = [], {}, {}
    window_ok = (end - start).days + 1 <= MAX_WINDOW_DAYS
    for sid, s in by_sid.items():
        spec = specs.get(sid, {})
        if "watch_run" in spec:
            if spec["watch_run"] is None:
                continue
            if "watch" not in destinations:
                problems.append(f"watch_not_requested:{sid}")
                continue
            if s["kind"] != "run":
                problems.append(f"watch_run_on_non_run:{sid}")
                continue
            wid = (prior_runs.get(sid) or {}).get("id") or watch_run_id(athlete, sid)
            try:
                w = watch_workout(s, spec["watch_run"], defaults, wid)
            except (KeyError, TypeError, ValueError, AttributeError):
                problems.append(f"invalid_watch_run:{sid}")
                continue
            if w.get("pacer") is not None:
                try:
                    validate_pacer(w["pacer"])
                except ValueError:
                    problems.append(f"invalid_pacer:{sid}")
            w_loc = w.get("location", "outdoor")
            for step_alert in ("warmup_alert", "cooldown_alert"):
                if step_alert in w:
                    try:
                        validate_alert(w[step_alert], location=w_loc)
                    except ValueError:
                        problems.append(f"invalid_{step_alert}:{sid}")
            for iv in w["intervals"]:
                if isinstance(iv, dict) and "work_pace_limit" in iv:
                    try:
                        validate_pace_limit(iv["work_pace_limit"])
                    except ValueError:
                        problems.append(f"invalid_pace_limit:{sid}")
                for iv_alert in ("work_alert", "recovery_alert"):
                    if isinstance(iv, dict) and iv_alert in iv:
                        try:
                            validate_alert(iv[iv_alert], location=w_loc)
                        except ValueError:
                            problems.append(f"invalid_{iv_alert}:{sid}")
            origin = "planned"
        elif sid in prior_runs:
            w = copy.deepcopy(prior_runs[sid])
            origin = "carried"
            try:
                first = session_window(s)[0]
            except Exception:  # noqa: BLE001 - a session without a window counts as moved
                first = None
            if _local_date(w) != str(first):
                warnings.append(f"watch_run_not_carried_date_changed:{sid}")
                continue
        else:
            if (
                "watch" in destinations
                and s.get("kind") == "run"
                and completion_tracked(s)
                and session_is_remaining(s, now)
            ):
                warnings.append(f"run_without_watch_run:{sid}")
            continue
        local = _local_date(w)
        if local is None or not str(start) <= local <= str(end):
            if origin == "carried":
                warnings.append(f"watch_run_not_carried_outside_program:{sid}")
            else:
                problems.append(f"watch_run_outside_program:{sid}")
            continue
        try:
            if window_ok:
                check_watch_document(
                    dict(
                        version=1,
                        approval_id="pending",
                        week_start=str(start),
                        week_end=str(end),
                        workouts=[w],
                    ),
                    str(start),
                    str(end),
                )
        except RunningPlanError:
            problems.append(f"invalid_watch_run:{sid}")
            continue
        workouts.append(w)
        watch_sessions[sid] = w["id"]
        watch_origins[sid] = origin
    document = None
    if workouts:
        workouts.sort(key=lambda w: datetime.fromisoformat(w["scheduled_at"]))
        document = dict(
            version=1,
            approval_id=None,
            week_start=str(start),
            week_end=str(end),
            workouts=workouts,
            sessions=watch_sessions,
        )
        if not window_ok:
            problems.append("watch_window_longer_than_14_days")
        elif len(workouts) > MAX_RUNS:
            problems.append("more_than_7_watch_runs")
        else:
            try:
                check_watch_document(
                    {**document, "approval_id": "pending"}, str(start), str(end)
                )
            except RunningPlanError:
                problems.append("invalid_watch_document")

    manifest["publication_plan"] = dict(
        version=1,
        destinations=list(destinations),
        hevy=dict(
            folder_title=folder_title,
            folder_id=folder_id,
            routines=routines,
        ),
        watch=dict(document=document, origins=watch_origins),
        carried_sessions=carried,
        warnings=warnings,
    )
    try:
        manifest = validate_manifest(manifest, athlete)
    except PublicationError as exc:
        problems.append(f"calendar_manifest:{exc}")
    if problems:
        raise PlanError(problems)
    return manifest, plan_report(manifest)


def plan_report(manifest):
    extra = manifest["publication_plan"]
    doc = extra["watch"]["document"] or {}
    by_id = {wid: sid for sid, wid in doc.get("sessions", {}).items()}
    return dict(
        program_id=manifest["program_id"],
        revision=manifest["revision"],
        window=[manifest["target_start"], manifest["target_end"]],
        destinations=extra["destinations"],
        sessions=[
            dict(
                session_id=s["session_id"],
                date=s["date"],
                kind=s["kind"],
                title=s["event"]["summary"],
                track_completion=s["track_completion"],
                origin="carried"
                if s["session_id"] in extra["carried_sessions"]
                else "planned",
                event_id=s.get("event_id"),
            )
            for s in manifest["sessions"]
        ],
        hevy=dict(
            folder_title=extra["hevy"]["folder_title"],
            routines={
                sid: (
                    "carry"
                    if r["action"] == "carry"
                    else "update"
                    if r["prior_routine_id"]
                    else "create"
                )
                for sid, r in extra["hevy"]["routines"].items()
            },
        ),
        watch=[
            dict(
                session_id=by_id[w["id"]],
                title=w["title"],
                scheduled_at=w["scheduled_at"],
                origin=extra["watch"]["origins"][by_id[w["id"]]],
            )
            for w in doc.get("workouts", [])
        ],
        warnings=extra["warnings"],
    )


# --------------------------------------------------------------------------- Hevy client + idempotent sync


class HevyClient:
    """Minimal Hevy REST client for routines. Only GETs are retried automatically."""

    def __init__(self, api_key, session=None):
        if not api_key:
            raise PublicationError("hevy_api_key_required")
        self.headers = {
            "api-key": api_key,
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        if session is None:
            import requests
            from requests.adapters import HTTPAdapter
            from urllib3.util.retry import Retry

            session = requests.Session()
            session.mount(
                "https://",
                HTTPAdapter(
                    max_retries=Retry(
                        total=3,
                        backoff_factor=1,
                        status_forcelist=[429, 500, 502, 503, 504],
                        allowed_methods={"GET"},
                    )
                ),
            )
        self.http = session

    def _call(self, method, path, body=None):
        r = self.http.request(
            method, HEVY_BASE_URL + path, headers=self.headers, json=body, timeout=30
        )
        if r.status_code >= 400:
            raise PublicationError(
                f"hevy_{method.lower()}_failed:{r.status_code}:{(r.text or '')[:200]}"
            )
        return r.json() if r.text else {}

    def _pages(self, path, key, size):
        items, page = [], 1
        while True:
            data = self._call("GET", f"{path}?page={page}&pageSize={size}")
            batch = data.get(key) or []
            items.extend(batch)
            if not batch or page >= data.get("page_count", 1):
                return items
            page += 1

    def templates(self):
        return self._pages("/exercise_templates", "exercise_templates", 100)

    def folders(self):
        return self._pages("/routine_folders", "routine_folders", 10)

    def routines(self):
        return self._pages("/routines", "routines", 10)

    def create_folder(self, title):
        return self._call(
            "POST", "/routine_folders", {"routine_folder": {"title": title}}
        )["routine_folder"]["id"]

    def routine(self, routine_id):
        body = self._call("GET", f"/routines/{routine_id}")
        return body.get("routine", body)

    def create_routine(self, payload, folder_id):
        body = self._call(
            "POST", "/routines", {"routine": {**payload, "folder_id": folder_id}}
        )
        made = body.get("routine", body)
        return (made[0] if isinstance(made, list) else made)["id"]

    def update_routine(self, routine_id, payload):
        # Hevy's PUT does not move routines between folders.
        self._call("PUT", f"/routines/{routine_id}", {"routine": payload})


def pending_plan(state):
    p = state.get(KEY, {}).get("pending")
    if not p:
        raise PublicationError("no_pending_publication")
    extra = p["manifest"].get("publication_plan")
    if not extra:
        raise PublicationError("pending_publication_has_no_plan")
    return p, extra


def sync_hevy(store, client, clock):
    """Write the pending publication's Hevy routines. Safe to re-run after any failure."""
    state = store.read()
    pending, extra = pending_plan(state)
    fingerprint, hevy = pending["fingerprint"], extra["hevy"]

    def record(change):
        def op(s):
            s = copy.deepcopy(s)
            p = s.get(KEY, {}).get("pending")
            if not p or p["fingerprint"] != fingerprint:
                raise PublicationError("pending_publication_changed")
            ledger = p.setdefault("hevy", {"folder": None, "routines": {}})
            change(ledger)
            return s, copy.deepcopy(ledger)

        return store.mutate(op)

    ledger = copy.deepcopy(pending.get("hevy") or {"folder": None, "routines": {}})
    writes = {sid: r for sid, r in hevy["routines"].items() if r["action"] == "write"}
    folder_id = hevy.get("folder_id")
    if hevy.get("folder_title") and any(
        not r["prior_routine_id"] for r in writes.values()
    ):
        title = hevy["folder_title"].strip()
        if (ledger.get("folder") or {}).get("state") != "ready":
            record(
                lambda h: h.update(
                    folder=dict(
                        state="intent", title=title, intent_at=clock().isoformat()
                    )
                )
            )
            # Find-before-create makes a lost folder-create response safe to retry.
            found = [
                f for f in client.folders() if (f.get("title") or "").strip() == title
            ]
            if len(found) > 1:
                raise PublicationError("hevy_folder_ambiguous")
            fid = found[0]["id"] if found else client.create_folder(title)
            ledger = record(
                lambda h: h.update(
                    folder=dict(
                        state="ready",
                        title=title,
                        folder_id=fid,
                        ready_at=clock().isoformat(),
                    )
                )
            )
        folder_id = ledger["folder"]["folder_id"]

    for sid, spec in writes.items():
        entry = ledger["routines"].get(sid) or {}
        if (
            entry.get("state") == "verified"
            and entry.get("payload_hash") == spec["payload_hash"]
        ):
            continue
        rid = entry.get("routine_id") or spec["prior_routine_id"]
        if not rid and entry.get("state") == "intent":
            # A create may have been accepted with a lost response: adopt it rather than duplicate it.
            since = aware(entry["intent_at"]) - timedelta(minutes=5)
            found = [
                r
                for r in client.routines()
                if (r.get("title") or "").strip() == spec["payload"]["title"]
                and (folder_id is None or r.get("folder_id") == folder_id)
                and (not r.get("created_at") or aware(r["created_at"]) >= since)
            ]
            if len(found) > 1:
                raise PublicationError(f"hevy_duplicate_routines:{sid}")
            if found:
                rid = found[0]["id"]
        action = "update" if rid else "create"
        intent = dict(
            state="intent",
            action=action,
            routine_id=rid,
            payload_hash=spec["payload_hash"],
            intent_at=clock().isoformat(),
        )
        ledger = record(
            lambda h, sid=sid, intent=intent: h["routines"].__setitem__(sid, intent)
        )
        if rid:
            client.update_routine(rid, spec["payload"])
        else:
            rid = client.create_routine(spec["payload"], folder_id)
        ledger = record(
            lambda h, sid=sid, rid=rid: h["routines"][sid].update(
                state="written", routine_id=rid, written_at=clock().isoformat()
            )
        )
        readback = client.routine(rid)
        mismatches = routine_mismatches(
            spec["payload"], readback, folder_id if action == "create" else None
        )
        result = (
            dict(state="mismatch", problems=mismatches)
            if mismatches
            else dict(state="verified", problems=[])
        )
        result["exercises"] = routine_snapshot(readback)
        ledger = record(
            lambda h, sid=sid, result=result: h["routines"][sid].update(
                verified_at=clock().isoformat(), **result
            )
        )

    for sid, spec in hevy["routines"].items():
        if (
            spec["action"] != "carry"
            or (ledger["routines"].get(sid) or {}).get("state") == "verified"
        ):
            continue
        try:
            client.routine(spec["routine_id"])
            result = dict(state="verified", problems=[])
        except PublicationError as exc:
            if ":404:" not in str(exc):
                raise
            result = dict(state="missing", problems=["routine_not_found"])
        ledger = record(
            lambda h, sid=sid, spec=spec, result=result: h["routines"].__setitem__(
                sid,
                dict(
                    action="carry",
                    routine_id=spec["routine_id"],
                    verified_at=clock().isoformat(),
                    **result,
                ),
            )
        )

    rows = {
        sid: {
            k: ledger["routines"].get(sid, {}).get(k)
            for k in ("action", "state", "routine_id", "problems")
        }
        for sid in hevy["routines"]
    }
    complete = all(rows[sid]["state"] == "verified" for sid in writes)
    return dict(
        status="verified" if complete else "incomplete",
        folder_id=folder_id,
        routines=rows,
    )


# --------------------------------------------------------------------------- Commit + receipt


def finalize_plan(state, snapshot, now):
    """Commit the Calendar readback and attach Hevy IDs + the Watch document atomically."""
    pending = state.get(KEY, {}).get("pending")
    extra = ((pending or {}).get("manifest") or {}).get("publication_plan")
    if not extra:
        return finalize(state, snapshot, now)
    hevy, ledger = extra["hevy"], (pending.get("hevy") or {})
    rows, hevy_receipt, warnings, specs = {}, {}, list(extra["warnings"]), {}
    for sid, spec in hevy["routines"].items():
        entry = (ledger.get("routines") or {}).get(sid) or {}
        if spec["action"] == "write":
            if (
                entry.get("state") != "verified"
                or entry.get("payload_hash") != spec["payload_hash"]
            ):
                raise PublicationError("hevy_routines_not_verified")
            rows[sid] = entry["routine_id"]
            specs[sid] = dict(
                captured_at=entry["verified_at"],
                routine_id=entry["routine_id"],
                title=spec["payload"]["title"],
                exercises=entry.get("exercises") or routine_snapshot(spec["payload"]),
            )
            hevy_receipt[sid] = dict(
                routine_id=entry["routine_id"],
                origin=entry["action"] + "d",
                verified_at=entry["verified_at"],
            )
        elif entry.get("state") == "missing":
            warnings.append(f"carried_hevy_routine_missing:{sid}")
        else:
            rows[sid] = spec["routine_id"]
            if spec.get("spec"):
                specs[sid] = copy.deepcopy(spec["spec"])
            hevy_receipt[sid] = dict(
                routine_id=spec["routine_id"],
                origin="carried",
                verified_at=entry.get("verified_at"),
            )
    folder_id = (ledger.get("folder") or {}).get("folder_id") or hevy.get("folder_id")
    state, approval = finalize(state, snapshot, now)
    approval = state["approved_coaching_weeks"][state["current_approved_coaching_week"]]
    impl, aid = approval["implementation_state"], approval["approval_id"]
    receipt = impl["publication_receipt"]
    destinations = ["calendar"]
    if rows:
        impl["hevy_routines"] = dict(
            folder_id=folder_id,
            routines=rows,
            prior_folder_id=hevy.get("folder_id"),
            routine_specs=specs,
        )
        if any(r["origin"] != "carried" for r in hevy_receipt.values()):
            destinations.append("hevy")
            receipt["hevy_verified_at"] = max(
                r["verified_at"]
                for r in hevy_receipt.values()
                if r["origin"] != "carried"
            )
    doc = copy.deepcopy(extra["watch"]["document"])
    watch_receipt = dict(status="none", workouts=[])
    if doc:
        doc["approval_id"] = aid
        try:
            validate_document(doc, approval)
        except RunningPlanError:
            raise PublicationError("watch_document_invalid") from None
        impl["watch_running_workouts"] = doc
        origins = extra["watch"]["origins"]
        if "planned" in origins.values():
            destinations.append("watch")
        watch_receipt = dict(
            status="attached",
            approval_id=aid,
            window=[doc["week_start"], doc["week_end"]],
            workouts=[
                dict(session_id=sid, id=wid, origin=origins[sid])
                for sid, wid in doc["sessions"].items()
            ],
        )
    receipt.update(
        destinations=destinations,
        hevy=dict(folder_id=folder_id, routines=hevy_receipt),
        watch=watch_receipt,
        carried_sessions=list(extra["carried_sessions"]),
        warnings=warnings,
    )
    return state, approval


def publication_receipt(approval):
    """One receipt covering Calendar, Hevy and Watch for an approval."""
    if not approval:
        raise PublicationError("no_approved_program")
    impl = approval.get("implementation_state") or {}
    r = impl.get("publication_receipt") or {}
    sessions = r.get("sessions") or {}
    return dict(
        status=r.get("status"),
        approval_id=approval["approval_id"],
        program_id=approval.get("program_id"),
        revision=approval.get("revision"),
        destinations=r.get("destinations"),
        calendar=dict(
            verified_at=r.get("calendar_verified_at"),
            sessions=[
                dict(
                    session_id=d["session_id"],
                    date=d.get("date"),
                    kind=d.get("kind"),
                    event_id=(sessions.get(d["session_id"]) or {}).get(
                        "event_id", d.get("event_id")
                    ),
                )
                for d in approval.get("plan", {}).get("days", [])
                if d.get("session_id")
            ],
        ),
        hevy=r.get("hevy")
        or dict(
            folder_id=(impl.get("hevy_routines") or {}).get("folder_id"),
            routines=(impl.get("hevy_routines") or {}).get("routines", {}),
        ),
        watch=r.get("watch")
        or dict(status="attached" if impl.get("watch_running_workouts") else "none"),
        carried_sessions=r.get("carried_sessions", []),
        warnings=r.get("warnings", []),
    )
