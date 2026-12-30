"""Companion iOS app API endpoints: status, approved week, check-ins, and weigh-ins.

All endpoints use the athlete's device bearer token (validated by ``trainer.server``
before calling here) and reuse canonical PostgreSQL state (``approved_coaching_weeks``,
``post_workout_review_v1``, ``bodyweight_v1``, ``workout``, ``daily_metrics``).
No coaching plan is ever changed by this module.
"""

from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
import json
from zoneinfo import ZoneInfo

from trainer import (
    benchmarks,
    bodyweight,
    coaching_publication,
    exercise_library,
    food_log_reminder,
    food_report,
    nutrition,
    post_workout_review,
    running_workout_delivery,
    settings,
    state_store,
)
from trainer.db import (
    LiftSetRepository,
    SourceConnectionRepository,
    WorkoutRepository,
)
from trainer.discord_checkins import APP_SCOPE
from trainer.exercise_selection import constraint_hits
from trainer.state_store import StateStore
from trainer.trainer_core import (
    LIFT_SOURCES,
    approved,
    aware_instant,
    is_lift_source,
    kind as workout_kind,
    overlaps,
    workout_effort,
)

UTC = timezone.utc
MAX_CHECKIN_BODY = 64 * 1024
MAX_BODYWEIGHT_BODY = 16 * 1024
MAX_PROFILE_BODY = 4 * 1024
PROFILE_SEXES = ("male", "female")
BIRTHDAY_FIELDS = ("birth_year", "birth_month", "birth_day")
MAX_LIFT_WORKOUT_BODY = 256 * 1024
MAX_LIFT_SETS = 200
MAX_NOTES_CHARS = 4000
MAX_CLIENT_ID_CHARS = 128
VALID_SET_TYPES = frozenset(("normal", "warmup", "dropset", "failure"))


class MobileAPIError(Exception):
    def __init__(self, status, code):
        super().__init__(code)
        self.status = status
        self.code = code


def _athlete_zone(athlete_row=None):
    return (
        (athlete_row or {}).get("current_tz")
        or (athlete_row or {}).get("home_tz")
        or settings.get("athlete", "time_zone")
        or "America/Los_Angeles"
    )


def _athlete_units(athlete_row=None):
    configured = settings.get("athlete", "units")
    if configured in ("lb", "kg"):
        return configured
    pref = (athlete_row or {}).get("unit_pref")
    return "kg" if pref == "metric" else "lb"


def _athlete_name(athlete_row=None):
    return (
        settings.get("athlete", "name") or (athlete_row or {}).get("name") or "Athlete"
    )


def _fetch_athlete(cur, athlete):
    cur.execute(
        """SELECT athlete_id, name, home_tz, current_tz, unit_pref
        FROM athlete WHERE athlete_id=%s""",
        (athlete,),
    )
    row = cur.fetchone()
    if not row:
        raise MobileAPIError(503, "athlete_unavailable")
    return dict(row)


def read_status(db, athlete):
    """Authenticated liveness + athlete preferences for app pairing and diagnostics."""
    with db.get_cursor() as cur:
        athlete_row = _fetch_athlete(cur, athlete)
        cur.execute(
            """SELECT max(generated_at) AS latest_generated_at
            FROM health_upload_receipt WHERE athlete_id=%s""",
            (athlete,),
        )
        receipt = cur.fetchone() or {}
        latest = receipt.get("latest_generated_at")
    return {
        "version": 1,
        "status": "ok",
        "athlete_name": _athlete_name(athlete_row),
        "time_zone": _athlete_zone(athlete_row),
        "units": _athlete_units(athlete_row),
        "last_upload_at": latest.isoformat() if isinstance(latest, datetime) else None,
        "capabilities": {
            "week_view": True,
            "checkins": True,
            "bodyweight": True,
            "watch_runs": True,
            "lifts": True,
            "nutrition": True,
            "nutrition_reports": True,
            "runs_history": True,
            "metrics": True,
            "profile": True,
        },
    }


def _empty_running_workouts():
    return {
        "version": 1,
        "approval_id": None,
        "week_start": None,
        "week_end": None,
        "workouts": [],
    }


def _extract_watch_document(approval):
    raw = (approval.get("implementation_state") or {}).get("watch_running_workouts")
    if not raw:
        return _empty_running_workouts(), {}
    validated = running_workout_delivery.validate_document(raw, approval)
    by_id = {w["id"]: w for w in validated["workouts"]}
    by_session = {
        sid: by_id[wid]
        for sid, wid in (raw.get("sessions") or {}).items()
        if wid in by_id
    }
    return validated, by_session


def _to_float(val):
    if val is None:
        return None
    if isinstance(val, Decimal):
        return float(val)
    return float(val)


def _epley_1rm(weight_kg, reps):
    if weight_kg is None or reps is None or weight_kg <= 0 or reps <= 0:
        return None
    if reps == 1:
        return round(float(weight_kg), 2)
    return round(float(weight_kg) * (1.0 + float(reps) / 30.0), 2)


def _expand_prescribed_sets(ex):
    """Normalize routine_specs set prescriptions (Hevy list or coaching spec count/list)."""
    raw_sets = ex.get("sets")
    defaults = {
        k: ex.get(k)
        for k in (
            "reps",
            "rep_range",
            "rep_range_start",
            "rep_range_end",
            "weight_lb",
            "weight_kg",
            "duration_seconds",
        )
        if ex.get(k) is not None
    }
    if isinstance(raw_sets, int) and 1 <= raw_sets <= 20:
        rows = [dict(defaults) for _ in range(raw_sets)]
    elif isinstance(raw_sets, list):
        rows = [{**defaults, **s} for s in raw_sets if isinstance(s, dict)]
    else:
        rows = []

    prescribed = []
    for s in rows:
        set_type = str(s.get("type") or s.get("set_type") or "normal").lower()
        if set_type not in VALID_SET_TYPES:
            set_type = "normal"

        weight_kg = None
        if s.get("weight_kg") is not None and not isinstance(s.get("weight_kg"), bool):
            weight_kg = round(float(s["weight_kg"]), 2)
        elif s.get("weight_lb") is not None and not isinstance(
            s.get("weight_lb"), bool
        ):
            weight_kg = round(float(s["weight_lb"]) / bodyweight.LB_PER_KG, 2)

        rep_start = s.get("rep_range_start")
        rep_end = s.get("rep_range_end")
        rng = s.get("rep_range")
        if isinstance(rng, dict):
            rep_start = rng.get("start", rep_start)
            rep_end = rng.get("end", rep_end)
        elif isinstance(rng, (list, tuple)) and len(rng) == 2:
            rep_start, rep_end = rng[0], rng[1]

        reps = s.get("reps")
        dur = s.get("duration_seconds")
        prescribed.append(
            {
                "set_type": set_type,
                "target_weight_kg": weight_kg,
                "target_reps": int(reps) if reps is not None else None,
                "rep_range_start": int(rep_start) if rep_start is not None else None,
                "rep_range_end": int(rep_end) if rep_end is not None else None,
                "duration_seconds": int(dur) if dur is not None else None,
            }
        )
    return prescribed


def _format_exercises(spec, lib_index=None):
    """Turn a saved routine spec into structured display + prescription data for the phone."""
    result = []
    for ex in (spec or {}).get("exercises") or []:
        if not isinstance(ex, dict) or not ex.get("title"):
            continue
        title = str(ex["title"])
        prescribed = _expand_prescribed_sets(ex)
        working = [s for s in prescribed if s["set_type"] != "warmup"]
        chosen = working or prescribed
        reps_vals = [s["target_reps"] for s in chosen if s["target_reps"] is not None]
        rep_start = [
            s["rep_range_start"] for s in chosen if s["rep_range_start"] is not None
        ]
        rep_end = [s["rep_range_end"] for s in chosen if s["rep_range_end"] is not None]
        rep_label = None
        if rep_start and rep_end:
            lo, hi = min(rep_start), max(rep_end)
            rep_label = f"{lo}-{hi}" if lo != hi else str(lo)
        elif reps_vals:
            lo, hi = min(reps_vals), max(reps_vals)
            rep_label = f"{lo}-{hi}" if lo != hi else str(lo)

        ex_id = ex.get("exercise_id")
        if not ex_id and lib_index is not None:
            ex_id = exercise_library.resolve(title, index=lib_index)
        rest_seconds = ex.get("rest_seconds")
        if isinstance(rest_seconds, bool) or not isinstance(rest_seconds, int):
            rest_seconds = None

        result.append(
            {
                "title": title,
                "exercise_id": ex_id,
                "sets": len(chosen) if chosen else None,
                "reps": rep_label,
                "notes": (str(ex["notes"])[:300] if ex.get("notes") else None),
                "rest_seconds": rest_seconds,
                "prescribed_sets": prescribed,
            }
        )
    return result


def _completed_days(cur, athlete, start_iso, end_iso):
    """Synced workouts inside the approved week window."""
    start_dt = datetime.fromisoformat(start_iso + "T00:00:00+00:00") - timedelta(days=1)
    end_dt = datetime.fromisoformat(end_iso + "T23:59:59+00:00") + timedelta(days=1)
    cur.execute(
        """SELECT source, workout_type, start_time, end_time, duration_min
        FROM workout
        WHERE athlete_id=%s AND start_time >= %s AND start_time <= %s
        ORDER BY start_time""",
        (athlete, start_dt, end_dt),
    )
    return [dict(r) for r in cur.fetchall()]


def _workout_completed_on_day(workouts, local_day, session_kind, zone_name):
    if session_kind not in ("run", "lift"):
        return False
    zone = ZoneInfo(zone_name)
    for w in workouts:
        if workout_kind(w) != session_kind:
            continue
        started = aware_instant(w["start_time"]).astimezone(zone).date()
        if str(started) == local_day:
            return True
    return False


def _session_from_day(
    day,
    default_zone,
    watch_by_session,
    watch_by_day,
    routine_specs,
    workouts,
    lib_index=None,
):
    event = day.get("event") or {}
    zone_name = day.get("zone") or default_zone
    start_obj = event.get("start") or {}
    end_obj = event.get("end") or {}
    all_day = bool(start_obj.get("date") and not start_obj.get("dateTime"))
    start_iso = start_obj.get("dateTime") or start_obj.get("date")
    end_iso = end_obj.get("dateTime") or end_obj.get("date")
    if day.get("date"):
        local_day = str(day["date"])
    elif start_obj.get("dateTime"):
        local_day = str(
            aware_instant(start_obj["dateTime"]).astimezone(ZoneInfo(zone_name)).date()
        )
    elif start_obj.get("date"):
        local_day = str(start_obj["date"])
    else:
        return None

    sid = str(day.get("session_id") or f"{local_day}:{day.get('kind', 'session')}")
    session_kind = str(day.get("kind") or "recovery")
    title = str(event.get("summary") or day.get("title") or session_kind.title())
    description = (
        coaching_publication.description_text(event.get("description"))
        if event.get("description")
        else None
    )
    watch_run = watch_by_session.get(sid) or (
        watch_by_day.get(local_day) if session_kind == "run" else None
    )
    exercises = _format_exercises((routine_specs or {}).get(sid), lib_index=lib_index)
    tracked = coaching_publication.completion_tracked(day)
    completed = _workout_completed_on_day(workouts, local_day, session_kind, zone_name)
    return {
        "id": sid,
        "date": local_day,
        "title": title,
        "kind": session_kind,
        "start_time": start_iso,
        "end_time": end_iso,
        "all_day": all_day,
        "timezone": zone_name,
        "description": description or None,
        "track_completion": tracked,
        "completed": completed,
        "exercises": exercises,
        "watch_run": watch_run,
    }


def _session_from_schedule_row(row, default_zone, watch_by_day, workouts, idx):
    local_day = str(row["date"])
    zone_name = row.get("zone") or default_zone
    session_kind = str(row.get("kind") or ("lift" if row.get("routine") else "run"))
    all_day = bool(row.get("allDay"))
    start_iso = (
        local_day if all_day or not row.get("start") else f"{local_day}T{row['start']}"
    )
    end_iso = (
        local_day if all_day or not row.get("end") else f"{local_day}T{row['end']}"
    )
    watch_run = watch_by_day.get(local_day) if session_kind == "run" else None
    tracked = row.get("track_completion")
    if not isinstance(tracked, bool):
        tracked = session_kind in ("run", "lift")
    completed = _workout_completed_on_day(workouts, local_day, session_kind, zone_name)
    return {
        "id": f"sched-{local_day}-{idx}",
        "date": local_day,
        "title": str(row.get("title") or session_kind.title()),
        "kind": session_kind,
        "start_time": start_iso,
        "end_time": end_iso,
        "all_day": all_day,
        "timezone": zone_name,
        "description": None,
        "track_completion": tracked,
        "completed": completed,
        "exercises": [],
        "watch_run": watch_run,
    }


def read_approved_week(db, athlete):
    """Return the full current approved coaching week for the iOS Week view."""
    with db.get_cursor() as cur:
        athlete_row = _fetch_athlete(cur, athlete)
        default_zone = _athlete_zone(athlete_row)
        approval = state_store.approved_week(cur, athlete)
        if not approval or approval.get("status") != "approved":
            return {
                "version": 1,
                "approval_id": None,
                "title": None,
                "week_start": None,
                "week_end": None,
                "time_zone": default_zone,
                "sessions": [],
                "running_workouts": _empty_running_workouts(),
            }
        plan = approval.get("plan") or {}
        week_start = plan.get("target_start")
        week_end = plan.get("target_end")
        workouts = (
            _completed_days(cur, athlete, week_start, week_end)
            if week_start and week_end
            else []
        )

    running_doc, watch_by_session = _extract_watch_document(approval)
    watch_by_day = {}
    for w in running_doc["workouts"]:
        local = (
            aware_instant(w["scheduled_at"]).astimezone(ZoneInfo(w["timezone"])).date()
        )
        watch_by_day[str(local)] = w

    impl = approval.get("implementation_state") or {}
    routine_specs = (impl.get("hevy_routines") or {}).get("routine_specs") or {}
    lib_index = (
        exercise_library.name_index(exercise_library.load()) if routine_specs else None
    )

    sessions = []
    days = plan.get("days") or []
    if days:
        for d in days:
            if not isinstance(d, dict):
                continue
            item = _session_from_day(
                d,
                default_zone,
                watch_by_session,
                watch_by_day,
                routine_specs,
                workouts,
                lib_index=lib_index,
            )
            if item:
                sessions.append(item)
    else:
        receipt = post_workout_review.published_receipt(approval) or {}
        for idx, row in enumerate(receipt.get("schedule") or []):
            if isinstance(row, dict) and row.get("date"):
                sessions.append(
                    _session_from_schedule_row(
                        row, default_zone, watch_by_day, workouts, idx
                    )
                )

    sessions.sort(key=lambda s: (s["date"], s["all_day"], s["start_time"] or ""))
    return {
        "version": 1,
        "approval_id": approval.get("approval_id"),
        "title": plan.get("title") or "Approved Week",
        "week_start": week_start,
        "week_end": week_end,
        "time_zone": default_zone,
        "sessions": sessions,
        "running_workouts": running_doc,
    }


def _ensure_review_state(root, now):
    existing = root.get(post_workout_review.STATE_KEY)
    if isinstance(existing, dict) and "sessions" in existing:
        existing.setdefault("outbox", {})
        existing.setdefault("processed_replies", {})
        existing.setdefault("enabled_at", (now - timedelta(days=2)).isoformat())
        return existing
    return post_workout_review.new_state(
        now - timedelta(days=2), user_id=APP_SCOPE, channel_id=APP_SCOPE, cursor="0"
    )


def _sync_review_sessions(db, athlete, now):
    """Discover newly uploaded workouts into ``post_workout_review_v1`` without Discord."""
    store = StateStore(db, athlete, create=True)
    with db.get_cursor() as cur:
        athlete_row = _fetch_athlete(cur, athlete)
        cur.execute(
            """SELECT source, external_id, workout_type, start_time, end_time,
                      duration_min, avg_heart_rate_bpm, effort_score_estimated,
                      effort_score_user, notes
               FROM workout
               WHERE athlete_id=%s AND end_time >= %s AND end_time <= %s
               ORDER BY start_time""",
            (athlete, now - post_workout_review.MAX_SYNC_DELAY, now),
        )
        rows = [dict(r) for r in cur.fetchall()]
        concerns = state_store.active_concerns(cur, athlete)
        lift_ids = [
            r["external_id"]
            for r in rows
            if is_lift_source(r["source"]) and r.get("external_id")
        ]
        titles = {}
        if lift_ids:
            cur.execute(
                """SELECT source, workout_external_id, exercise_title FROM lift_set
                WHERE athlete_id=%s AND source=ANY(%s) AND workout_external_id=ANY(%s)""",
                (athlete, list(LIFT_SOURCES), lift_ids),
            )
            for row in cur.fetchall():
                wid = row["workout_external_id"]
                src = row.get("source")
                titles.setdefault(wid, set()).add(row["exercise_title"])
                if src:
                    titles.setdefault((src, wid), set()).add(row["exercise_title"])

    library = exercise_library.load() if concerns else {}

    with store.locked() as tx:
        root = tx.state
        approval = approved(root)
        state = _ensure_review_state(root, now)
        before = json.dumps(state, sort_keys=True, default=str)
        post_workout_review.discover(state, rows, approval, now)
        post_workout_review.refresh_scores(state, rows)
        for s in state["sessions"].values():
            if s.get("kind") not in ("run", "lift"):
                continue
            if now - post_workout_review.seen_at(s) > post_workout_review.PROMPT_WINDOW:
                continue
            if "tracked_concerns" not in s:
                found = post_workout_review.loaded_concerns(
                    s, concerns, titles, library
                )
                if s["kind"] == "run" or found or post_workout_review.has_hevy(s):
                    s["tracked_concerns"] = found
        after = json.dumps(state, sort_keys=True, default=str)
        if after != before or post_workout_review.STATE_KEY not in root:
            root[post_workout_review.STATE_KEY] = state
            tx.replace(root)
        bw_state = root.get(bodyweight.KEY) or {}
        return athlete_row, state, bw_state, library


def _bodyweight_snapshot(db, athlete, athlete_row, bw_state, now):
    zone_name = _athlete_zone(athlete_row)
    today = now.astimezone(ZoneInfo(zone_name)).date()
    first = today - timedelta(days=27)
    with db.get_cursor() as cur:
        records = bodyweight.weight_records(cur, athlete, today, first, bw_state)
    today_rec = records.get(today)
    latest_day = max(records) if records else None
    latest_rec = records[latest_day] if latest_day else None
    try:
        cfg = bodyweight.config()
    except ValueError:
        cfg = {"enabled": True, "prompt_time": time(7, 30), "deadline": time(10, 30)}
    return {
        "logged_today": today_rec is not None,
        "local_date": str(today),
        "today_weight_lb": (
            round(today_rec["weight_kg"] * bodyweight.LB_PER_KG, 1)
            if today_rec
            else None
        ),
        "today_weight_kg": today_rec["weight_kg"] if today_rec else None,
        "latest_weight_lb": (
            round(latest_rec["weight_kg"] * bodyweight.LB_PER_KG, 1)
            if latest_rec
            else None
        ),
        "latest_weight_kg": latest_rec["weight_kg"] if latest_rec else None,
        "latest_date": str(latest_day) if latest_day else None,
        "prompt_enabled": bool(cfg.get("enabled", True)),
        "prompt_time": cfg["prompt_time"].strftime("%H:%M"),
    }


def _pending_checkin_item(sid, s, state, now, library):
    kind = s.get("kind")
    if kind not in ("run", "lift"):
        return None
    status = s.get("review_status")
    seen = post_workout_review.seen_at(s)
    end = aware_instant(s["end_time"])

    if status == "awaiting_post_workout_feedback":
        if now - seen > post_workout_review.PROMPT_WINDOW:
            return None
        phase = "post"
        ready_at = (
            (end + post_workout_review.SCORE_WAIT).isoformat()
            if post_workout_review.awaiting_score(s, now)
            else end.isoformat()
        )
        effort = workout_effort({"effort_scores": s.get("effort_scores")})
        ask_effort = effort is None
        prompt = post_workout_review.post_content(s, state, now, library)
        concerns = list(s.get("tracked_concerns") or [])
        return {
            "id": sid,
            "phase": phase,
            "kind": kind,
            "title": f"{post_workout_review.session_label(s)} · {float(s['duration_min']):.0f} min",
            "local_day": s["local_day"],
            "ended_at": end.isoformat(),
            "ready_at": ready_at,
            "duration_min": round(float(s["duration_min"]), 1),
            "ask_effort": ask_effort,
            "apple_effort_score": effort["value"] if effort else None,
            "apple_effort_source": effort["source"] if effort else None,
            "ask_changes": kind == "lift",
            "tracked_concerns": [
                {
                    "concern_id": c["concern_id"],
                    "part": c["part"],
                    "phase": c["phase"],
                    "pain_limit": c.get("pain_limit"),
                }
                for c in concerns
            ],
            "prompt": prompt,
        }

    if (
        status == "awaiting_next_morning_feedback"
        and post_workout_review.needs_morning(s)
        and now >= post_workout_review.next_morning(s, state)
        and now < post_workout_review.morning_expiry(s, state)
    ):
        parts = post_workout_review.tracked_parts([s])
        concerns = list(s.get("tracked_concerns") or [])
        part_text = " and ".join(parts)
        verb = "does" if len(parts) == 1 else "do"
        return {
            "id": sid,
            "phase": "morning",
            "kind": kind,
            "title": f"Next-morning check · {post_workout_review.session_label(s)}",
            "local_day": s["local_day"],
            "ended_at": end.isoformat(),
            "ready_at": post_workout_review.next_morning(s, state).isoformat(),
            "duration_min": round(float(s["duration_min"]), 1),
            "ask_effort": False,
            "apple_effort_score": None,
            "apple_effort_source": None,
            "ask_changes": False,
            "tracked_concerns": [
                {
                    "concern_id": c["concern_id"],
                    "part": c["part"],
                    "phase": c["phase"],
                    "pain_limit": c.get("pain_limit"),
                }
                for c in concerns
            ],
            "prompt": (
                f"Next-morning check after your {post_workout_review.session_label(s)}: "
                f"how {verb} your {part_text} feel this morning (pain 0–10, stiffness, or any change at rest)?"
            ),
        }
    return None


def read_pending_checkins(db, athlete, now=None):
    """Return open post-workout / next-morning check-ins and today's weigh-in status."""
    now = now or datetime.now(UTC)
    athlete_row, state, bw_state, library = _sync_review_sessions(db, athlete, now)
    items = []
    for sid, s in state["sessions"].items():
        item = _pending_checkin_item(sid, s, state, now, library)
        if item:
            items.append(item)
    items.sort(key=lambda x: x["ended_at"], reverse=True)
    return {
        "version": 1,
        "generated_at": now.isoformat(),
        "units": _athlete_units(athlete_row),
        "items": items,
        "bodyweight": _bodyweight_snapshot(db, athlete, athlete_row, bw_state, now),
    }


def _parse_json_body(body):
    try:
        parsed = json.loads(body)
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise MobileAPIError(422, "invalid_json") from None
    if not isinstance(parsed, dict):
        raise MobileAPIError(422, "invalid_json")
    return parsed


def _birthday_part(data, key, low, high):
    value = data.get(key)
    if value is None:
        return None
    if (
        isinstance(value, bool)
        or not isinstance(value, int)
        or not low <= value <= high
    ):
        raise MobileAPIError(422, "invalid_birthday")
    return value


def update_profile(db, athlete, body, now=None):
    """Save the optional birthday and sex; they only unlock benchmark percentiles."""
    now = now or datetime.now(UTC)
    data = _parse_json_body(body)
    updates = {}
    if any(key in data for key in BIRTHDAY_FIELDS):
        if "birth_year" not in data:
            raise MobileAPIError(422, "invalid_birthday")
        year = _birthday_part(data, "birth_year", 1, 9999)
        month = _birthday_part(data, "birth_month", 1, 12)
        day = _birthday_part(data, "birth_day", 1, 31)
        if (month is not None and year is None) or (day is not None and month is None):
            raise MobileAPIError(422, "invalid_birthday")
        if year is None:
            updates["dob"] = None
        else:
            # athlete.dob is a full DATE. A year alone is stored as July 1 and a month
            # and year as the 15th, so the age derived from the stand-in day is never
            # more than about six months off. The stored day is never echoed back.
            try:
                dob = date(year, month or 7, day or (15 if month else 1))
            except ValueError:
                raise MobileAPIError(422, "invalid_birthday") from None
            if benchmarks.age_from_dob(dob, as_of=now) is None:
                raise MobileAPIError(422, "invalid_birthday")
            updates["dob"] = dob
    if "sex" in data:
        if data["sex"] is not None and data["sex"] not in PROFILE_SEXES:
            raise MobileAPIError(422, "invalid_sex")
        updates["sex"] = data["sex"]

    with db.get_cursor() as cur:
        if updates:
            assignments = ", ".join(f"{column}=%s" for column in updates)
            cur.execute(
                f"""UPDATE athlete SET {assignments}, updated_at=NOW()
                WHERE athlete_id=%s RETURNING dob, sex""",
                (*updates.values(), athlete),
            )
        else:
            cur.execute("SELECT dob, sex FROM athlete WHERE athlete_id=%s", (athlete,))
        row = cur.fetchone()
    if not row:
        raise MobileAPIError(503, "athlete_unavailable")
    sex = {"M": "male", "F": "female"}.get(benchmarks.normalize_sex(row.get("sex")))
    return {
        "version": 1,
        "status": "saved",
        "age": benchmarks.age_from_dob(row.get("dob"), as_of=now),
        "sex": sex,
    }


def _validate_client_id(raw):
    if (
        not isinstance(raw, str)
        or not 8 <= len(raw.strip()) <= MAX_CLIENT_ID_CHARS
        or any(ch.isspace() for ch in raw)
    ):
        raise MobileAPIError(422, "invalid_client_id")
    return raw.strip()


def record_checkin_reply(db, athlete, body, now=None):
    """Idempotently save an in-app workout check-in reply into ``post_workout_review_v1``."""
    now = now or datetime.now(UTC)
    data = _parse_json_body(body)
    client_id = _validate_client_id(data.get("client_id"))
    sid = data.get("session_id")
    phase = data.get("phase")
    if not isinstance(sid, str) or not sid or phase not in ("post", "morning"):
        raise MobileAPIError(422, "invalid_checkin_target")

    effort_raw = data.get("effort_0_10")
    effort = None
    if effort_raw is not None:
        if isinstance(effort_raw, bool) or not isinstance(effort_raw, (int, float)):
            raise MobileAPIError(422, "invalid_effort")
        effort = round(float(effort_raw), 1)
        if not 0.0 <= effort <= 10.0:
            raise MobileAPIError(422, "invalid_effort")

    notes = data.get("notes")
    if notes is None:
        notes = ""
    if not isinstance(notes, str) or len(notes) > MAX_NOTES_CHARS:
        raise MobileAPIError(422, "invalid_notes")
    notes = notes.strip()

    pain_scores_raw = data.get("pain_scores")
    pain_scores = {}
    if pain_scores_raw is not None:
        if not isinstance(pain_scores_raw, dict) or len(pain_scores_raw) > 20:
            raise MobileAPIError(422, "invalid_pain_scores")
        for key, val in pain_scores_raw.items():
            if (
                not isinstance(key, str)
                or not key
                or isinstance(val, bool)
                or not isinstance(val, (int, float))
                or not 0.0 <= float(val) <= 10.0
            ):
                raise MobileAPIError(422, "invalid_pain_scores")
            pain_scores[key] = round(float(val), 1)

    if effort is None and not notes and not pain_scores:
        raise MobileAPIError(422, "empty_checkin_reply")
    # Returned on retries too: the first response may never have reached the phone.
    urgent = post_workout_review.urgent_in_app(notes, pain_scores)

    parts = []
    if effort is not None:
        parts.append(f"Effort {effort:g}/10.")
    if pain_scores:
        parts.append(
            "Pain: "
            + ", ".join(
                f"{cid} {score:g}/10" for cid, score in sorted(pain_scores.items())
            )
            + "."
        )
    if notes:
        parts.append(notes)
    text = " ".join(parts)[:MAX_NOTES_CHARS]

    reply_key = f"app:{client_id}"
    store = StateStore(db, athlete, create=True)
    with store.locked() as tx:
        root = tx.state
        state = root.get(post_workout_review.STATE_KEY)
        if not isinstance(state, dict) or sid not in (state.get("sessions") or {}):
            raise MobileAPIError(404, "checkin_session_not_found")
        state.setdefault("processed_replies", {})
        state.setdefault("outbox", {})
        if reply_key in state["processed_replies"]:
            session = state["sessions"][sid]
            return {
                "status": "recorded",
                "duplicate": True,
                "session_id": sid,
                "review_status": session.get("review_status"),
                "recorded_at": now.isoformat(),
                "urgent": urgent,
            }

        session = state["sessions"][sid]
        extracted = post_workout_review.extract_feedback(text, allow_bare_effort=False)
        entry = {
            **extracted,
            "effort_0_10": effort if effort is not None else extracted["effort_0_10"],
            "message_id": reply_key,
            "source": "ios_app",
            "received_at": now.isoformat(),
            "phase": phase,
        }
        if pain_scores:
            entry["pain_scores"] = pain_scores
        if urgent:
            entry["urgent"] = {k: urgent[k] for k in ("level", "signs")}
        if session.get("tracked_concerns"):
            entry["concern_ids"] = [
                t["concern_id"] for t in session["tracked_concerns"]
            ]
        session.setdefault("feedback", []).append(entry)

        late_morning = (
            phase == "post"
            and post_workout_review.needs_morning(session)
            and now >= post_workout_review.next_morning(session, state)
        )
        if phase == "post":
            session["review_status"] = (
                "awaiting_next_morning_feedback"
                if post_workout_review.needs_morning(session) and not late_morning
                else "ready_for_coach_review"
            )
            if late_morning:
                session["morning_combined_with_post"] = True
        else:
            session["review_status"] = "ready_for_coach_review"

        post_workout_review.answer_in_app(
            state,
            sid,
            ("post:", "morning:")
            if (phase == "morning" or late_morning)
            else ("post:",),
            reply_key,
        )

        state["processed_replies"][reply_key] = sid
        post_workout_review.record_urgent_in_app(state, reply_key, urgent, now)
        root[post_workout_review.STATE_KEY] = state
        tx.replace(root)
        review_status = session["review_status"]

    return {
        "status": "recorded",
        "duplicate": False,
        "session_id": sid,
        "review_status": review_status,
        "recorded_at": now.isoformat(),
        "urgent": urgent,
    }


def record_bodyweight(db, athlete, body, now=None):
    """Idempotently save an in-app weigh-in into ``bodyweight_v1``."""
    now = now or datetime.now(UTC)
    data = _parse_json_body(body)
    client_id = _validate_client_id(data.get("client_id"))
    raw_weight = data.get("weight")
    unit = str(data.get("unit") or "").strip().lower()
    if (
        isinstance(raw_weight, bool)
        or not isinstance(raw_weight, (int, float))
        or unit not in ("lb", "kg")
    ):
        raise MobileAPIError(422, "invalid_bodyweight")
    value = round(float(raw_weight), 2)
    bounds = bodyweight.LB_RANGE if unit == "lb" else bodyweight.KG_RANGE
    if not bounds[0] <= value <= bounds[1]:
        raise MobileAPIError(422, "bodyweight_out_of_range")

    weight_lb = (
        round(value, 2) if unit == "lb" else round(value * bodyweight.LB_PER_KG, 2)
    )
    weight_kg = (
        round(value / bodyweight.LB_PER_KG, 3) if unit == "lb" else round(value, 3)
    )

    recorded_raw = data.get("recorded_at")
    if recorded_raw:
        try:
            recorded_at = aware_instant(recorded_raw)
        except (TypeError, ValueError):
            raise MobileAPIError(422, "invalid_recorded_at") from None
        if abs((recorded_at - now).total_seconds()) > 7 * 86400:
            raise MobileAPIError(422, "invalid_recorded_at")
    else:
        recorded_at = now

    with db.get_cursor() as cur:
        athlete_row = _fetch_athlete(cur, athlete)
    zone_name = _athlete_zone(athlete_row)

    local_date_raw = data.get("local_date")
    if local_date_raw:
        try:
            day = date.fromisoformat(str(local_date_raw))
        except ValueError:
            raise MobileAPIError(422, "invalid_local_date") from None
        today = now.astimezone(ZoneInfo(zone_name)).date()
        if abs((day - today).days) > 7:
            raise MobileAPIError(422, "invalid_local_date")
        day_str = str(day)
    else:
        day_str = str(recorded_at.astimezone(ZoneInfo(zone_name)).date())

    message_id = f"app:{client_id}"
    store = StateStore(db, athlete, create=True)
    with store.locked() as tx:
        root = tx.state
        bw = root.get(bodyweight.KEY)
        if not isinstance(bw, dict) or "entries" not in bw:
            bw = bodyweight.new_state(
                now, channel_id=APP_SCOPE, user_id=APP_SCOPE, cursor="0"
            )
        bw.setdefault("entries", {})
        bw.setdefault("outbox", {})

        existing = bw["entries"].get(day_str)
        if existing and existing.get("message_id") == message_id:
            return {
                "status": "recorded",
                "duplicate": True,
                "local_date": day_str,
                "weight_lb": existing["weight_lb"],
                "weight_kg": existing["weight_kg"],
            }

        entry = {
            "weight_kg": weight_kg,
            "weight_lb": weight_lb,
            "value_entered": value,
            "unit_entered": unit,
            "unit_assumed": False,
            "source": "ios_app",
            "message_id": message_id,
            "recorded_at": recorded_at.isoformat(),
            "local_date": day_str,
            "timezone": zone_name,
        }
        if existing:
            entry["replaced"] = (
                [
                    {
                        k: existing.get(k)
                        for k in ("weight_lb", "message_id", "recorded_at")
                    }
                ]
                + existing.get("replaced", [])
            )[:5]
        bw["entries"][day_str] = entry
        queued = bw["outbox"].get("prompt:" + day_str)
        if queued and queued.get("status") == "pending":
            queued["status"] = "expired"
            queued["answered_in_app"] = message_id

        root[bodyweight.KEY] = bw
        tx.replace(root)

    return {
        "status": "recorded",
        "duplicate": False,
        "local_date": day_str,
        "weight_lb": weight_lb,
        "weight_kg": weight_kg,
    }


def _canonical_exercise_id(raw_id, title, library, lib_index):
    if raw_id and raw_id in library:
        return raw_id
    if title:
        resolved = exercise_library.resolve(title, index=lib_index)
        if resolved:
            return resolved
    return raw_id or f"custom:{exercise_library.exercise_name(title or 'exercise')}"


def read_exercises(db, athlete):
    """Return the curated exercise taxonomy, athlete custom exercises, last_performed sets, and active injury concerns."""
    library = exercise_library.load()
    lib_index = exercise_library.name_index(library)

    with db.get_cursor() as cur:
        athlete_row = _fetch_athlete(cur, athlete)
        zone = ZoneInfo(_athlete_zone(athlete_row))
        concerns = state_store.active_concerns(cur, athlete)
        cur.execute(
            """WITH latest AS (
                   SELECT DISTINCT ON (exercise_id, exercise_title)
                          exercise_id, exercise_title, source, workout_external_id
                   FROM lift_set
                   WHERE athlete_id=%s AND source=ANY(%s)
                   ORDER BY exercise_id, exercise_title, performed_at DESC
               )
               SELECT s.source, s.workout_external_id, s.exercise_id, s.exercise_title,
                      s.weight_kg, s.reps, s.rpe, s.set_type, s.set_order, s.performed_at
               FROM lift_set s
               JOIN latest l
                 ON l.source=s.source
                AND l.workout_external_id=s.workout_external_id
                AND l.exercise_id IS NOT DISTINCT FROM s.exercise_id
                AND l.exercise_title IS NOT DISTINCT FROM s.exercise_title
               WHERE s.athlete_id=%s
               ORDER BY s.performed_at DESC, s.set_order ASC""",
            (athlete, list(LIFT_SOURCES), athlete),
        )
        set_rows = [dict(r) for r in cur.fetchall()]

    # Group sets by canonical exercise_id -> latest workout_external_id
    latest_workout_by_ex = {}
    sets_by_ex_workout = {}
    custom_exercises = {}

    for row in set_rows:
        raw_id = row.get("exercise_id") or ""
        title = row.get("exercise_title") or raw_id or "Custom Exercise"
        ex_id = _canonical_exercise_id(raw_id, title, library, lib_index)
        if ex_id not in library and ex_id not in custom_exercises:
            custom_exercises[ex_id] = title

        wid = row.get("workout_external_id") or ""
        src = row.get("source") or "opentrainer"
        perf = aware_instant(row["performed_at"])
        wkey = (src, wid)
        prev = latest_workout_by_ex.get(ex_id)
        if prev is None or perf > prev[0]:
            latest_workout_by_ex[ex_id] = (perf, wkey)
        sets_by_ex_workout.setdefault((ex_id, wkey), []).append(row)

    def _last_performed_for(ex_id):
        info = latest_workout_by_ex.get(ex_id)
        if not info:
            return None
        perf_dt, wkey = info
        rows = sorted(
            sets_by_ex_workout.get((ex_id, wkey), []),
            key=lambda s: (
                int(s.get("set_order") or 0),
                str(s.get("performed_at") or ""),
            ),
        )
        return {
            "date": str(perf_dt.astimezone(zone).date()),
            "workout_id": wkey[1],
            "sets": [
                {
                    "set_order": int(s.get("set_order") or idx + 1),
                    "set_type": str(s.get("set_type") or "normal"),
                    "weight_kg": _to_float(s.get("weight_kg")),
                    "reps": int(s["reps"]) if s.get("reps") is not None else None,
                    "rpe": _to_float(s.get("rpe")),
                }
                for idx, s in enumerate(rows)
            ],
        }

    exercises = []
    for ex_id, entry in sorted(
        library.items(), key=lambda item: item[1]["hevy_name"].lower()
    ):
        tier_actions = entry.get("tier_actions") or {}
        t3 = tier_actions.get("tier_3_swap") or {}
        t4 = tier_actions.get("tier_4_swap") or {}
        exercises.append(
            {
                "id": ex_id,
                "title": entry["hevy_name"],
                "aliases": list(entry.get("aliases") or []),
                "modality": entry.get("modality") or "strength",
                "movement_pattern": entry.get("movement_pattern") or "other",
                "primary_muscles": list(entry.get("primary_muscles") or []),
                "equipment": entry.get("equipment") or "other",
                "joint_stress_points": list(entry.get("joint_stress_points") or []),
                "tier_3_swap_id": t3.get("exercise_id"),
                "tier_3_swap_reason": t3.get("reason"),
                "tier_3_swap_load_scale": _to_float(t3.get("load_scale")),
                "tier_4_swap_id": t4.get("exercise_id"),
                "tier_4_swap_reason": t4.get("reason"),
                "tier_4_swap_load_scale": _to_float(t4.get("load_scale")),
                "is_custom": False,
                "last_performed": _last_performed_for(ex_id),
            }
        )

    for ex_id, title in sorted(
        custom_exercises.items(), key=lambda item: item[1].lower()
    ):
        exercises.append(
            {
                "id": ex_id,
                "title": title,
                "aliases": [],
                "modality": "strength",
                "movement_pattern": "other",
                "primary_muscles": [],
                "equipment": "other",
                "joint_stress_points": [],
                "tier_3_swap_id": None,
                "tier_3_swap_reason": None,
                "tier_3_swap_load_scale": None,
                "tier_4_swap_id": None,
                "tier_4_swap_reason": None,
                "tier_4_swap_load_scale": None,
                "is_custom": True,
                "last_performed": _last_performed_for(ex_id),
            }
        )

    formatted_concerns = []
    for c in concerns:
        if (
            c.get("status") != "active"
            or c.get("phase") not in post_workout_review.PHASE_NOTE
        ):
            continue
        loads_rule = c.get("loads")
        loaded_ids = []
        if isinstance(loads_rule, dict):
            rule = {"id": "x", "match": loads_rule}
            loaded_ids = sorted(
                k for k, entry in library.items() if constraint_hits(k, entry, [rule])
            )
        formatted_concerns.append(
            {
                "concern_id": c["id"],
                "part": post_workout_review.concern_part(c),
                "region": str(c.get("canonical_region") or c.get("region") or ""),
                "phase": c["phase"],
                "pain_limit": c.get("pain_limit"),
                "loaded_exercise_ids": loaded_ids,
            }
        )

    return {
        "version": 1,
        "units": _athlete_units(athlete_row),
        "active_concerns": formatted_concerns,
        "exercises": exercises,
    }


def _validate_inline_checkin(raw):
    """Validate optional inline checkin payload; returns None if empty/omitted."""
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise MobileAPIError(422, "invalid_checkin")

    effort_raw = raw.get("effort_0_10")
    effort = None
    if effort_raw is not None:
        if isinstance(effort_raw, bool) or not isinstance(effort_raw, (int, float)):
            raise MobileAPIError(422, "invalid_effort")
        effort = round(float(effort_raw), 1)
        if not 0.0 <= effort <= 10.0:
            raise MobileAPIError(422, "invalid_effort")

    notes = raw.get("notes")
    if notes is None:
        notes = ""
    if not isinstance(notes, str) or len(notes) > MAX_NOTES_CHARS:
        raise MobileAPIError(422, "invalid_notes")
    notes = notes.strip()

    pain_scores_raw = raw.get("pain_scores")
    pain_scores = {}
    if pain_scores_raw is not None:
        if not isinstance(pain_scores_raw, dict) or len(pain_scores_raw) > 20:
            raise MobileAPIError(422, "invalid_pain_scores")
        for key, val in pain_scores_raw.items():
            if (
                not isinstance(key, str)
                or not key
                or isinstance(val, bool)
                or not isinstance(val, (int, float))
                or not 0.0 <= float(val) <= 10.0
            ):
                raise MobileAPIError(422, "invalid_pain_scores")
            pain_scores[key] = round(float(val), 1)

    if effort is None and not notes and not pain_scores:
        return None
    return {"effort_0_10": effort, "notes": notes, "pain_scores": pain_scores}


def _parse_lift_workout_payload(body, now):
    data = _parse_json_body(body)
    client_id = _validate_client_id(data.get("client_id"))
    workout_id = _validate_client_id(data.get("workout_id"))

    title = data.get("title")
    if title is None or title == "":
        title = "Strength Training"
    if not isinstance(title, str) or len(title.strip()) > 200:
        raise MobileAPIError(422, "invalid_title")
    title = title.strip() or "Strength Training"

    planned_session_id = data.get("planned_session_id")
    if planned_session_id is not None:
        if (
            not isinstance(planned_session_id, str)
            or not 1 <= len(planned_session_id.strip()) <= 128
        ):
            raise MobileAPIError(422, "invalid_planned_session_id")
        planned_session_id = planned_session_id.strip()

    try:
        start_time = aware_instant(data.get("start_time"))
        end_time = aware_instant(data.get("end_time"))
    except (TypeError, ValueError):
        raise MobileAPIError(422, "invalid_workout_time") from None

    if (
        end_time < start_time
        or (end_time - start_time) > timedelta(hours=12)
        or end_time > now + timedelta(hours=1)
        or start_time < now - timedelta(days=365)
    ):
        raise MobileAPIError(422, "invalid_workout_time")

    notes = data.get("notes")
    if notes is None:
        notes = ""
    if not isinstance(notes, str) or len(notes) > MAX_NOTES_CHARS:
        raise MobileAPIError(422, "invalid_notes")
    notes = notes.strip()

    raw_sets = data.get("sets")
    if not isinstance(raw_sets, list) or not 1 <= len(raw_sets) <= MAX_LIFT_SETS:
        raise MobileAPIError(422, "invalid_sets")

    library = exercise_library.load()
    lib_index = exercise_library.name_index(library)

    parsed_sets = []
    seen_set_ids = set()
    for idx, s in enumerate(raw_sets):
        if not isinstance(s, dict):
            raise MobileAPIError(422, "invalid_sets")
        sid = s.get("id")
        if (
            not isinstance(sid, str)
            or not 1 <= len(sid.strip()) <= 128
            or any(ch.isspace() for ch in sid)
            or sid.strip() in seen_set_ids
        ):
            raise MobileAPIError(422, "invalid_set_id")
        sid = sid.strip()
        seen_set_ids.add(sid)

        ex_id_raw = s.get("exercise_id")
        ex_title = s.get("exercise_title")
        if (
            not isinstance(ex_id_raw, str)
            or not 1 <= len(ex_id_raw.strip()) <= 128
            or not isinstance(ex_title, str)
            or not 1 <= len(ex_title.strip()) <= 200
        ):
            raise MobileAPIError(422, "invalid_set_exercise")
        ex_title = ex_title.strip()
        ex_id = _canonical_exercise_id(ex_id_raw.strip(), ex_title, library, lib_index)

        set_order = s.get("set_order", idx + 1)
        if (
            isinstance(set_order, bool)
            or not isinstance(set_order, int)
            or not 1 <= set_order <= MAX_LIFT_SETS
        ):
            raise MobileAPIError(422, "invalid_set_order")

        set_type = str(s.get("set_type") or "normal").strip().lower()
        if set_type not in VALID_SET_TYPES:
            raise MobileAPIError(422, "invalid_set_type")

        weight_kg = s.get("weight_kg")
        if weight_kg is not None:
            if isinstance(weight_kg, bool) or not isinstance(weight_kg, (int, float)):
                raise MobileAPIError(422, "invalid_set_weight")
            weight_kg = round(float(weight_kg), 2)
            if not 0.0 <= weight_kg <= 1000.0:
                raise MobileAPIError(422, "invalid_set_weight")

        reps = s.get("reps")
        if reps is not None:
            if (
                isinstance(reps, bool)
                or not isinstance(reps, int)
                or not 0 <= reps <= 1000
            ):
                raise MobileAPIError(422, "invalid_set_reps")

        rpe = s.get("rpe")
        if rpe is not None:
            if isinstance(rpe, bool) or not isinstance(rpe, (int, float)):
                raise MobileAPIError(422, "invalid_set_rpe")
            rpe = round(float(rpe), 1)
            if not 1.0 <= rpe <= 10.0:
                raise MobileAPIError(422, "invalid_set_rpe")

        perf_raw = s.get("performed_at")
        if perf_raw:
            try:
                performed_at = aware_instant(perf_raw)
            except (TypeError, ValueError):
                raise MobileAPIError(422, "invalid_performed_at") from None
        else:
            performed_at = end_time

        parsed_sets.append(
            {
                "external_id": sid,
                "workout_external_id": workout_id,
                "exercise_id": ex_id,
                "exercise_title": ex_title,
                "weight_kg": weight_kg,
                "reps": reps,
                "rpe": rpe,
                "set_type": set_type,
                "set_order": set_order,
                "performed_at": performed_at,
            }
        )

    checkin = _validate_inline_checkin(data.get("checkin"))
    return {
        "client_id": client_id,
        "workout_id": workout_id,
        "title": title,
        "planned_session_id": planned_session_id,
        "start_time": start_time,
        "end_time": end_time,
        "notes": notes,
        "sets": parsed_sets,
        "checkin": checkin,
        "library": library,
    }


def _record_lift_workout_in_tx(bound_db, athlete, parsed, now):
    workout_id = parsed["workout_id"]
    checkin = parsed["checkin"] or {}
    # Checked even when no check-in matches, and returned on retries: the first
    # response may never have reached the phone.
    urgent = post_workout_review.urgent_in_app(
        "\n".join(x for x in (parsed["notes"], checkin.get("notes")) if x),
        checkin.get("pain_scores"),
    )
    with bound_db.get_cursor() as cur:
        _fetch_athlete(cur, athlete)
        cur.execute(
            """SELECT external_id FROM workout
               WHERE athlete_id=%s AND source='opentrainer' AND external_id=%s""",
            (athlete, workout_id),
        )
        existing = cur.fetchone()
        if existing:
            cur.execute(
                """SELECT count(*) AS n FROM lift_set
                   WHERE athlete_id=%s AND source='opentrainer' AND workout_external_id=%s""",
                (athlete, workout_id),
            )
            count_row = cur.fetchone() or {}
            return {
                "status": "recorded",
                "duplicate": True,
                "workout_id": workout_id,
                "sets_saved": int(count_row.get("n") or 0),
                "checkin_recorded": False,
                "urgent": urgent,
            }

    duration_min = round(
        max(1.0, (parsed["end_time"] - parsed["start_time"]).total_seconds() / 60.0), 2
    )
    combined_notes = (
        f"{parsed['title']}\n{parsed['notes']}" if parsed["notes"] else parsed["title"]
    )[:MAX_NOTES_CHARS]

    workout_row = {
        "source": "opentrainer",
        "external_id": workout_id,
        "workout_type": "Strength Training",
        "start_time": parsed["start_time"],
        "end_time": parsed["end_time"],
        "duration_min": duration_min,
        "avg_heart_rate_bpm": None,
        "effort_score_estimated": None,
        "effort_score_user": None,
        "notes": combined_notes,
    }

    WorkoutRepository(bound_db).upsert_workouts(athlete, "opentrainer", [workout_row])
    LiftSetRepository(bound_db).replace_workout_sets(
        athlete, "opentrainer", workout_id, parsed["sets"]
    )
    src_repo = SourceConnectionRepository(bound_db)
    src_repo.upsert_connection(
        athlete,
        "opentrainer",
        status="active",
        metadata={"last_workout_id": workout_id},
    )
    src_repo.update_last_success(athlete, "opentrainer")

    with bound_db.get_cursor() as cur:
        concerns = state_store.active_concerns(cur, athlete)

    title_set = {s["exercise_title"] for s in parsed["sets"]}
    titles_map = {workout_id: title_set, ("opentrainer", workout_id): title_set}
    checkin_recorded = False

    store = StateStore(bound_db, athlete, create=True)
    with store.locked() as tx:
        root = tx.state
        approval = approved(root)
        state = _ensure_review_state(root, now)
        post_workout_review.discover(state, [workout_row], approval, now)

        alias = f"opentrainer:{workout_id}"
        target_sid = None
        target_session = None
        for sid, s in state["sessions"].items():
            if alias in s.get("aliases", []):
                target_sid = sid
                target_session = s
                break

        if target_session is not None:
            found = post_workout_review.loaded_concerns(
                target_session, concerns, titles_map, parsed["library"]
            )
            target_session["tracked_concerns"] = found
            if parsed["planned_session_id"]:
                target_session["planned_session_id"] = parsed["planned_session_id"]

            checkin = parsed["checkin"]
            if checkin is not None:
                reply_key = f"app:{parsed['client_id']}"
                state.setdefault("processed_replies", {})
                state.setdefault("outbox", {})
                if reply_key not in state["processed_replies"]:
                    parts = []
                    if checkin["effort_0_10"] is not None:
                        parts.append(f"Effort {checkin['effort_0_10']:g}/10.")
                    if checkin["pain_scores"]:
                        parts.append(
                            "Pain: "
                            + ", ".join(
                                f"{cid} {score:g}/10"
                                for cid, score in sorted(checkin["pain_scores"].items())
                            )
                            + "."
                        )
                    if checkin["notes"]:
                        parts.append(checkin["notes"])
                    text = " ".join(parts)[:MAX_NOTES_CHARS]

                    extracted = post_workout_review.extract_feedback(
                        text, allow_bare_effort=False
                    )
                    entry = {
                        **extracted,
                        "effort_0_10": (
                            checkin["effort_0_10"]
                            if checkin["effort_0_10"] is not None
                            else extracted["effort_0_10"]
                        ),
                        "message_id": reply_key,
                        "source": "ios_app",
                        "received_at": now.isoformat(),
                        "phase": "post",
                    }
                    if checkin["pain_scores"]:
                        entry["pain_scores"] = checkin["pain_scores"]
                    if urgent:
                        entry["urgent"] = {k: urgent[k] for k in ("level", "signs")}
                    if target_session.get("tracked_concerns"):
                        entry["concern_ids"] = [
                            t["concern_id"] for t in target_session["tracked_concerns"]
                        ]
                    target_session.setdefault("feedback", []).append(entry)

                    late_morning = post_workout_review.needs_morning(
                        target_session
                    ) and now >= post_workout_review.next_morning(target_session, state)
                    target_session["review_status"] = (
                        "awaiting_next_morning_feedback"
                        if post_workout_review.needs_morning(target_session)
                        and not late_morning
                        else "ready_for_coach_review"
                    )
                    if late_morning:
                        target_session["morning_combined_with_post"] = True

                    post_workout_review.answer_in_app(
                        state,
                        target_sid,
                        ("post:", "morning:") if late_morning else ("post:",),
                        reply_key,
                    )

                    state["processed_replies"][reply_key] = target_sid
                    checkin_recorded = True

        state.setdefault("outbox", {})
        post_workout_review.record_urgent_in_app(
            state, f"app:{parsed['client_id']}", urgent, now
        )
        root[post_workout_review.STATE_KEY] = state
        tx.replace(root)

    return {
        "status": "recorded",
        "duplicate": False,
        "workout_id": workout_id,
        "sets_saved": len(parsed["sets"]),
        "checkin_recorded": checkin_recorded,
        "urgent": urgent,
    }


def record_lift_workout(db, athlete, body, now=None):
    """Idempotently save a completed native OpenTrainer strength workout + optional inline check-in."""
    now = now or datetime.now(UTC)
    parsed = _parse_lift_workout_payload(body, now)

    if hasattr(db, "get_connection"):
        from trainer.server import TransactionDatabase

        with db.get_connection() as conn:
            bound = TransactionDatabase(conn)
            return _record_lift_workout_in_tx(bound, athlete, parsed, now)
    return _record_lift_workout_in_tx(db, athlete, parsed, now)


def read_lifts_history(db, athlete, limit=20, exercise_id=None):
    """Return recent completed strength workouts or per-exercise session history + best estimated 1RM."""
    try:
        limit_val = int(limit)
    except (TypeError, ValueError):
        limit_val = 20
    limit_val = max(1, min(100, limit_val))
    ex_filter = str(exercise_id).strip() if exercise_id else None

    library = exercise_library.load()
    lib_index = exercise_library.name_index(library)

    with db.get_cursor() as cur:
        athlete_row = _fetch_athlete(cur, athlete)
        units = _athlete_units(athlete_row)
        zone = ZoneInfo(_athlete_zone(athlete_row))

        if ex_filter:
            cur.execute(
                """SELECT DISTINCT exercise_id, exercise_title FROM lift_set
                   WHERE athlete_id=%s AND source=ANY(%s)""",
                (athlete, list(LIFT_SOURCES)),
            )
            titles = sorted(
                {
                    r["exercise_title"]
                    for r in cur.fetchall()
                    if r.get("exercise_title")
                    and _canonical_exercise_id(
                        r.get("exercise_id") or "",
                        r["exercise_title"],
                        library,
                        lib_index,
                    )
                    == ex_filter
                }
            )
            cur.execute(
                """SELECT s.source, s.external_id, s.workout_external_id, s.exercise_id,
                          s.exercise_title, s.weight_kg, s.reps, s.rpe, s.set_type,
                          s.set_order, s.performed_at, w.start_time, w.end_time, w.notes
                   FROM lift_set s
                   JOIN workout w
                     ON w.athlete_id=s.athlete_id
                    AND w.source=s.source
                    AND w.external_id=s.workout_external_id
                   WHERE s.athlete_id=%s AND s.source=ANY(%s)
                     AND (s.exercise_id=%s OR s.exercise_title=ANY(%s))
                   ORDER BY w.start_time DESC, s.set_order ASC""",
                (athlete, list(LIFT_SOURCES), ex_filter, titles),
            )
            rows = [dict(r) for r in cur.fetchall()]
            sessions_map = {}
            session_order = []
            best_1rm = None
            best_weight = None

            for row in rows:
                cid = _canonical_exercise_id(
                    row.get("exercise_id") or "",
                    row.get("exercise_title") or "",
                    library,
                    lib_index,
                )
                if cid != ex_filter and row.get("exercise_id") != ex_filter:
                    continue
                wkey = (row["source"], row["workout_external_id"])
                if wkey not in sessions_map:
                    if len(session_order) >= limit_val:
                        continue
                    session_order.append(wkey)
                    start_dt = aware_instant(row["start_time"])
                    sessions_map[wkey] = {
                        "workout_id": row["workout_external_id"],
                        "source": row["source"],
                        "date": str(start_dt.astimezone(zone).date()),
                        "start_time": start_dt.isoformat(),
                        "sets": [],
                    }
                w_kg = _to_float(row.get("weight_kg"))
                reps = int(row["reps"]) if row.get("reps") is not None else None
                stype = str(row.get("set_type") or "normal")
                if stype != "warmup":
                    if w_kg is not None and (best_weight is None or w_kg > best_weight):
                        best_weight = w_kg
                    est = _epley_1rm(w_kg, reps)
                    if est is not None and (best_1rm is None or est > best_1rm):
                        best_1rm = est
                sessions_map[wkey]["sets"].append(
                    {
                        "id": row["external_id"],
                        "set_order": int(row.get("set_order") or 1),
                        "set_type": stype,
                        "weight_kg": w_kg,
                        "reps": reps,
                        "rpe": _to_float(row.get("rpe")),
                    }
                )

            return {
                "version": 1,
                "units": units,
                "exercise_id": ex_filter,
                "best_estimated_1rm_kg": best_1rm,
                "best_weight_kg": best_weight,
                "sessions": [sessions_map[k] for k in session_order],
            }

        cur.execute(
            """SELECT source, external_id, workout_type, start_time, end_time, duration_min, notes
               FROM workout
               WHERE athlete_id=%s AND source=ANY(%s)
               ORDER BY start_time DESC
               LIMIT %s""",
            (athlete, list(LIFT_SOURCES), limit_val),
        )
        workouts = [dict(r) for r in cur.fetchall()]
        wids = [w["external_id"] for w in workouts]
        sets_by_workout = {}
        if wids:
            cur.execute(
                """SELECT source, external_id, workout_external_id, exercise_id,
                          exercise_title, weight_kg, reps, rpe, set_type, set_order, performed_at
                   FROM lift_set
                   WHERE athlete_id=%s AND source=ANY(%s) AND workout_external_id=ANY(%s)
                   ORDER BY set_order ASC, performed_at ASC""",
                (athlete, list(LIFT_SOURCES), wids),
            )
            for row in cur.fetchall():
                r = dict(row)
                sets_by_workout.setdefault(
                    (r["source"], r["workout_external_id"]), []
                ).append(r)

    formatted = []
    for w in workouts:
        wkey = (w["source"], w["external_id"])
        raw_sets = sets_by_workout.get(wkey, [])
        ex_order = []
        ex_map = {}
        total_vol = 0.0
        working_sets = 0

        for s in raw_sets:
            cid = _canonical_exercise_id(
                s.get("exercise_id") or "",
                s.get("exercise_title") or "",
                library,
                lib_index,
            )
            title = s.get("exercise_title") or cid
            if cid not in ex_map:
                ex_order.append(cid)
                ex_map[cid] = {
                    "exercise_id": cid,
                    "exercise_title": title,
                    "sets": [],
                }
            w_kg = _to_float(s.get("weight_kg"))
            reps = int(s["reps"]) if s.get("reps") is not None else None
            stype = str(s.get("set_type") or "normal")
            if stype != "warmup":
                working_sets += 1
                if w_kg is not None and reps is not None:
                    total_vol += w_kg * reps
            ex_map[cid]["sets"].append(
                {
                    "id": s["external_id"],
                    "set_order": int(s.get("set_order") or 1),
                    "set_type": stype,
                    "weight_kg": w_kg,
                    "reps": reps,
                    "rpe": _to_float(s.get("rpe")),
                }
            )

        notes_str = (w.get("notes") or "").strip()
        first_line = notes_str.splitlines()[0].strip() if notes_str else ""
        title = first_line or "Strength Training"
        start_dt = aware_instant(w["start_time"])
        end_dt = aware_instant(w["end_time"])

        formatted.append(
            {
                "workout_id": w["external_id"],
                "source": w["source"],
                "title": title,
                "date": str(start_dt.astimezone(zone).date()),
                "start_time": start_dt.isoformat(),
                "end_time": end_dt.isoformat(),
                "duration_min": round(float(w.get("duration_min") or 0.0), 1),
                "notes": notes_str or None,
                "total_sets": len(raw_sets),
                "working_sets": working_sets,
                "total_volume_kg": round(total_vol, 2),
                "exercises": [ex_map[cid] for cid in ex_order],
            }
        )

    return {
        "version": 1,
        "units": units,
        "workouts": formatted,
    }


def read_runs_history(db, athlete, limit=20):
    """Return recent completed running workouts for the unified Training tab."""
    try:
        limit_val = int(limit)
    except (TypeError, ValueError):
        limit_val = 20
    limit_val = max(1, min(100, limit_val))

    with db.get_cursor() as cur:
        athlete_row = _fetch_athlete(cur, athlete)
        units = _athlete_units(athlete_row)
        zone = ZoneInfo(_athlete_zone(athlete_row))
        cur.execute(
            """SELECT source, external_id, workout_type, start_time, end_time,
                      duration_min, distance_meters, avg_heart_rate_bpm,
                      effort_score_user, effort_score_estimated, notes
               FROM workout
               WHERE athlete_id=%s AND lower(workout_type) IN ('running', 'run')
               ORDER BY start_time DESC
               LIMIT %s""",
            (athlete, limit_val * 3),
        )
        rows = [{**r, "kind": "run"} for r in cur.fetchall()]

    runs = []
    kept = []
    for r in rows:
        if any(overlaps(r, k) for k in kept):
            continue
        kept.append(r)
        start_dt = aware_instant(r["start_time"])
        end_dt = aware_instant(r["end_time"])
        dur = round(float(r.get("duration_min") or 0.0), 1)
        dist = _to_float(r.get("distance_meters"))
        avg_hr = _to_float(r.get("avg_heart_rate_bpm"))
        effort = _to_float(r.get("effort_score_user"))
        if effort is None:
            effort = _to_float(r.get("effort_score_estimated"))
        notes_str = (r.get("notes") or "").strip()
        title = (notes_str.splitlines()[0].strip() if notes_str else "") or "Run"
        runs.append(
            {
                "workout_id": r["external_id"],
                "source": r["source"],
                "title": title,
                "date": str(start_dt.astimezone(zone).date()),
                "start_time": start_dt.isoformat(),
                "end_time": end_dt.isoformat(),
                "duration_min": dur,
                "distance_meters": round(dist, 1) if dist is not None else None,
                "avg_heart_rate_bpm": round(avg_hr, 1) if avg_hr is not None else None,
                "effort_score": effort,
            }
        )
        if len(runs) >= limit_val:
            break

    return {
        "version": 1,
        "units": units,
        "runs": runs,
    }


def read_nutrition_today(db, athlete, now=None):
    """Return today's protein/calorie summary, weekly target, logged items, and saved food portions."""
    now = now or datetime.now(UTC)
    with db.get_cursor() as cur:
        athlete_row = _fetch_athlete(cur, athlete)
        zone_name = _athlete_zone(athlete_row)
        today = now.astimezone(ZoneInfo(zone_name)).date()

        cur.execute(
            """SELECT id, local_date, item, words, portion_id, amount, nutrients, tolerance, status, logged_at
               FROM food_log
               WHERE athlete_id=%s AND local_date=%s
               ORDER BY logged_at ASC, id ASC""",
            (athlete, today),
        )
        raw_logs = []
        for r in cur.fetchall():
            row = dict(r)
            if isinstance(row.get("nutrients"), str):
                row["nutrients"] = json.loads(row["nutrients"])
            raw_logs.append(row)

        cur.execute(
            """SELECT id, name, portion, nutrients, tolerance, source
               FROM food_portion
               WHERE athlete_id=%s
               ORDER BY name ASC
               LIMIT 100""",
            (athlete,),
        )
        portions = []
        for r in cur.fetchall():
            row = dict(r)
            nut = row.get("nutrients") or {}
            if isinstance(nut, str):
                nut = json.loads(nut)
            portions.append(
                {
                    "id": int(row["id"]),
                    "name": row["name"],
                    "portion": row["portion"],
                    "protein_g": round(float(nut.get("protein_g") or 0), 1),
                    "kcal": round(float(nut["kcal"]), 1)
                    if nut.get("kcal") is not None
                    else None,
                    "tolerance": float(row.get("tolerance") or 0.15),
                }
            )

        bw_state = state_store.read_key(cur, athlete, bodyweight.KEY) or {}
        goals = state_store.read_key(cur, athlete, "athlete_goals_v1") or {}
        food_rem = state_store.read_key(cur, athlete, food_log_reminder.KEY) or {}
        first = nutrition.week_start(today) - timedelta(
            days=7 * nutrition.TARGET_LOOKBACK_WEEKS + 7
        )
        records = bodyweight.weight_records(cur, athlete, today, first, bw_state)

    weights_lb = {
        d: round(r["weight_kg"] * bodyweight.LB_PER_KG, 1) for d, r in records.items()
    }
    rule = nutrition.protein_target_rule(goals)
    target_info = nutrition.weekly_target(weights_lb, today, rule)
    if target_info.get("target_g") is None and weights_lb:
        latest_lb = weights_lb[max(weights_lb)]
        target_info["target_g"] = nutrition.round_target(rule["g_per_lb"] * latest_lb)

    summary = nutrition.day_summary(today, raw_logs, today, target_info)
    items = []
    for r in raw_logs:
        nut = r.get("nutrients") or {}
        logged_at = r.get("logged_at")
        items.append(
            {
                "id": int(r["id"]),
                "item": r["item"],
                "words": r.get("words") or r["item"],
                "portion_id": int(r["portion_id"])
                if r.get("portion_id") is not None
                else None,
                "amount": round(float(r.get("amount") or 1.0), 2),
                "protein_g": round(float(nut.get("protein_g") or 0.0), 1),
                "kcal": round(float(nut["kcal"]), 1)
                if nut.get("kcal") is not None
                else None,
                "status": r.get("status") or "estimated",
                "logged_at": logged_at.isoformat()
                if isinstance(logged_at, datetime)
                else str(logged_at or ""),
            }
        )

    raw_blurbs = (food_rem.get("app_entries") or {}).get(str(today)) or []
    blurbs = [
        {
            "id": str(b.get("client_id") or b.get("message_id") or idx),
            "text": str(b.get("text") or ""),
            "recorded_at": str(b.get("recorded_at") or ""),
            "status": str(b.get("status") or "pending_parse"),
        }
        for idx, b in enumerate(raw_blurbs)
        if isinstance(b, dict) and b.get("text")
    ]

    return {
        "version": 1,
        "local_date": str(today),
        "target_protein_g": summary["target_g"],
        "protein_g": summary["protein_g"],
        "kcal": summary["kcal"],
        "hit": summary["hit"],
        "items": items,
        "blurbs": blurbs,
        "portions": portions,
    }


def read_nutrition_reports(db, athlete, limit=7, now=None):
    """Food reports for finished days, newest first (docs/NUTRITION.md)."""
    try:
        limit_val = max(1, min(food_report.MAX_REPORTS, int(limit)))
    except (TypeError, ValueError):
        raise MobileAPIError(422, "invalid_limit") from None
    now = now or datetime.now(UTC)
    with db.get_cursor() as cur:
        zone_name = _athlete_zone(_fetch_athlete(cur, athlete))
        today = now.astimezone(ZoneInfo(zone_name)).date()
        bw_state = state_store.read_key(cur, athlete, bodyweight.KEY) or {}
        goals = state_store.read_key(cur, athlete, "athlete_goals_v1") or {}
        reports = food_report.read_reports(
            cur, athlete, today, limit_val, bw_state, goals
        )
    return {"version": 1, "today": str(today), "reports": reports}


def record_food_log(db, athlete, body, now=None):
    """Idempotently save a dictated food blurb or structured food item."""
    now = now or datetime.now(UTC)
    data = _parse_json_body(body)
    client_id = _validate_client_id(data.get("client_id"))

    with db.get_cursor() as cur:
        athlete_row = _fetch_athlete(cur, athlete)
    zone_name = _athlete_zone(athlete_row)
    today = now.astimezone(ZoneInfo(zone_name)).date()

    local_date_raw = data.get("local_date")
    if local_date_raw:
        try:
            day = date.fromisoformat(str(local_date_raw))
        except ValueError:
            raise MobileAPIError(422, "invalid_local_date") from None
        if abs((day - today).days) > 7:
            raise MobileAPIError(422, "invalid_local_date")
    else:
        day = today

    msg_id = f"app:{client_id}"

    # Mode 1: Free-text dictated daily diet blurb (no manual protein math required)
    raw_text = data.get("text")
    if raw_text is not None:
        if not isinstance(raw_text, str):
            raise MobileAPIError(422, "invalid_text")
        blurb_text = raw_text.strip()
        if not 1 <= len(blurb_text) <= MAX_NOTES_CHARS:
            raise MobileAPIError(422, "invalid_text")
        day_str = str(day)
        store = StateStore(db, athlete, create=True)
        with store.locked() as tx:
            root = tx.state
            rem = root.get(food_log_reminder.KEY)
            if not isinstance(rem, dict):
                rem = food_log_reminder.new_state(now, APP_SCOPE)
            rem.setdefault("outbox", {})
            entries_by_day = rem.setdefault("app_entries", {})
            day_entries = entries_by_day.setdefault(day_str, [])
            if any(
                isinstance(e, dict) and e.get("message_id") == msg_id
                for e in day_entries
            ):
                return {
                    "status": "recorded",
                    "duplicate": True,
                    "kind": "blurb",
                    "local_date": day_str,
                    "text": blurb_text,
                }
            day_entries.append(
                {
                    "client_id": client_id,
                    "message_id": msg_id,
                    "text": blurb_text,
                    "local_date": day_str,
                    "recorded_at": now.isoformat(),
                    "source": "ios_app",
                    "status": "pending_parse",
                }
            )
            reminder_key = "reminder:" + day_str
            queued = rem["outbox"].get(reminder_key)
            if queued is None:
                rem["outbox"][reminder_key] = {
                    "status": "expired",
                    "kind": "reminder",
                    "created_at": now.isoformat(),
                    "answered_in_app": msg_id,
                }
            elif queued.get("status") == "pending":
                queued["status"] = "expired"
                queued["answered_in_app"] = msg_id
            root[food_log_reminder.KEY] = rem
            tx.replace(root)
        return {
            "status": "recorded",
            "duplicate": False,
            "kind": "blurb",
            "local_date": day_str,
            "text": blurb_text,
        }

    amount_raw = data.get("amount", 1.0)
    if (
        isinstance(amount_raw, bool)
        or not isinstance(amount_raw, (int, float))
        or not 0.05 <= float(amount_raw) <= float(nutrition.MAX_AMOUNT)
    ):
        raise MobileAPIError(422, "invalid_amount")
    amount = round(float(amount_raw), 2)

    portion_id = data.get("portion_id")

    with db.get_cursor() as cur:
        cur.execute(
            """SELECT id, item, nutrients, status FROM food_log
               WHERE athlete_id=%s AND discord_message_id=%s AND item_index=0""",
            (athlete, msg_id),
        )
        existing = cur.fetchone()
        if existing:
            nut = existing.get("nutrients") or {}
            if isinstance(nut, str):
                nut = json.loads(nut)
            return {
                "status": "recorded",
                "duplicate": True,
                "local_date": str(day),
                "item": existing["item"],
                "protein_g": round(float(nut.get("protein_g") or 0.0), 1),
                "kcal": round(float(nut["kcal"]), 1)
                if nut.get("kcal") is not None
                else None,
            }

        if portion_id is not None:
            if isinstance(portion_id, bool) or not isinstance(portion_id, int):
                raise MobileAPIError(422, "invalid_portion_id")
            cur.execute(
                """SELECT id, name, portion, nutrients, tolerance
                   FROM food_portion
                   WHERE athlete_id=%s AND id=%s""",
                (athlete, portion_id),
            )
            portion = cur.fetchone()
            if not portion:
                raise MobileAPIError(404, "portion_not_found")
            base_nut = portion.get("nutrients") or {}
            if isinstance(base_nut, str):
                base_nut = json.loads(base_nut)
            protein_g = round(float(base_nut.get("protein_g") or 0.0) * amount, 1)
            kcal = (
                round(float(base_nut["kcal"]) * amount, 1)
                if base_nut.get("kcal") is not None
                else None
            )
            item_name = str(portion["name"])
            words = (
                str(data.get("words") or "").strip()
                or f"{amount:g} × {item_name} ({portion['portion']})"
            )[:400]
            tolerance = float(portion.get("tolerance") or 0.15)
            status = "confirmed"
            nutrients_obj = {"protein_g": protein_g}
            if kcal is not None:
                nutrients_obj["kcal"] = kcal
        else:
            item_name = str(data.get("item") or "").strip()
            if not 1 <= len(item_name) <= 200:
                raise MobileAPIError(422, "invalid_item")
            raw_p = data.get("protein_g")
            if (
                isinstance(raw_p, bool)
                or not isinstance(raw_p, (int, float))
                or not 0.0 <= float(raw_p) <= 500.0
            ):
                raise MobileAPIError(422, "invalid_protein")
            protein_g = round(float(raw_p) * amount, 1)
            raw_k = data.get("kcal")
            kcal = None
            if raw_k is not None:
                if (
                    isinstance(raw_k, bool)
                    or not isinstance(raw_k, (int, float))
                    or not 0.0 <= float(raw_k) <= 5000.0
                ):
                    raise MobileAPIError(422, "invalid_kcal")
                kcal = round(float(raw_k) * amount, 1)
            words = (str(data.get("words") or "").strip() or item_name)[:400]
            tolerance = nutrition.ESTIMATE_TOLERANCE
            status = "confirmed" if data.get("confirmed") is True else "estimated"
            nutrients_obj = {"protein_g": protein_g}
            if kcal is not None:
                nutrients_obj["kcal"] = kcal

        cur.execute(
            """INSERT INTO food_log
               (athlete_id, local_date, discord_message_id, item_index, words, item,
                portion_id, amount, nutrients, tolerance, status, logged_at)
               VALUES (%s, %s, %s, 0, %s, %s, %s, %s, %s::jsonb, %s, %s, %s)
               RETURNING id""",
            (
                athlete,
                day,
                msg_id,
                words,
                item_name,
                portion_id,
                amount,
                json.dumps(nutrients_obj),
                tolerance,
                status,
                now,
            ),
        )

    return {
        "status": "recorded",
        "duplicate": False,
        "local_date": str(day),
        "item": item_name,
        "protein_g": protein_g,
        "kcal": kcal,
    }


def read_metrics_overview(
    db,
    athlete,
    *,
    window="90d",
    baseline="trained",
    mode="current",
    now=None,
):
    """Read-only metrics overview for the companion iOS app."""
    from trainer import metrics_overview

    window_key = str(window or "90d").strip().lower()
    if window_key not in metrics_overview.VALID_WINDOWS:
        raise MobileAPIError(422, "invalid_window")
    baseline_key = str(baseline or "trained").strip().lower()
    if baseline_key not in ("general_pop", "trained", "openpowerlifting"):
        raise MobileAPIError(422, "invalid_baseline")
    mode_key = str(mode or "current").strip().lower()
    if mode_key not in metrics_overview.VALID_MODES:
        raise MobileAPIError(422, "invalid_mode")

    with db.get_cursor() as cur:
        try:
            return metrics_overview.build_metrics_overview(
                cur,
                athlete,
                window_days=metrics_overview.VALID_WINDOWS[window_key],
                baseline=baseline_key,
                mode=mode_key,
                now=now,
            )
        except LookupError:
            raise MobileAPIError(503, "athlete_unavailable") from None
