"""Companion iOS app API endpoints: status, approved week, check-ins, and weigh-ins.

All endpoints use the athlete's device bearer token (validated by ``trainer.server``
before calling here) and reuse canonical PostgreSQL state (``approved_coaching_weeks``,
``post_workout_review_v1``, ``bodyweight_v1``, ``workout``, ``daily_metrics``).
No coaching plan is ever changed by this module.
"""

from datetime import date, datetime, time, timedelta, timezone
import json
from zoneinfo import ZoneInfo

from trainer import (
    bodyweight,
    coaching_publication,
    exercise_library,
    post_workout_review,
    running_workout_delivery,
    settings,
    state_store,
)
from trainer.state_store import StateStore
from trainer.trainer_core import (
    approved,
    aware_instant,
    kind as workout_kind,
    workout_effort,
)

UTC = timezone.utc
MAX_CHECKIN_BODY = 64 * 1024
MAX_BODYWEIGHT_BODY = 16 * 1024
MAX_NOTES_CHARS = 4000
MAX_CLIENT_ID_CHARS = 128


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


def _format_exercises(spec):
    """Turn a saved Hevy routine spec into a compact display list for the phone."""
    result = []
    for ex in (spec or {}).get("exercises") or []:
        if not isinstance(ex, dict) or not ex.get("title"):
            continue
        sets = ex.get("sets") or []
        working = [s for s in sets if isinstance(s, dict) and s.get("type") != "warmup"]
        chosen = working or [s for s in sets if isinstance(s, dict)]
        reps_vals = [s.get("reps") for s in chosen if s.get("reps") is not None]
        rep_start = [
            s.get("rep_range_start") for s in chosen if s.get("rep_range_start")
        ]
        rep_end = [s.get("rep_range_end") for s in chosen if s.get("rep_range_end")]
        rep_label = None
        if rep_start and rep_end:
            lo, hi = min(rep_start), max(rep_end)
            rep_label = f"{lo}-{hi}" if lo != hi else str(lo)
        elif reps_vals:
            lo, hi = min(reps_vals), max(reps_vals)
            rep_label = f"{lo}-{hi}" if lo != hi else str(lo)
        result.append(
            {
                "title": str(ex["title"]),
                "sets": len(chosen) if chosen else None,
                "reps": rep_label,
                "notes": (str(ex["notes"])[:300] if ex.get("notes") else None),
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
    day, default_zone, watch_by_session, watch_by_day, routine_specs, workouts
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
    exercises = _format_exercises((routine_specs or {}).get(sid))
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

    sessions = []
    days = plan.get("days") or []
    if days:
        for d in days:
            if not isinstance(d, dict):
                continue
            item = _session_from_day(
                d, default_zone, watch_by_session, watch_by_day, routine_specs, workouts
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
        now - timedelta(days=2), user_id="app", channel_id="app", cursor="0"
    )


def _sync_review_sessions(db, athlete, now):
    """Discover newly uploaded workouts into ``post_workout_review_v1`` without Discord."""
    store = StateStore(db, athlete)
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
        hevy_ids = [
            r["external_id"]
            for r in rows
            if r["source"] == "hevy" and r.get("external_id")
        ]
        titles = {}
        if hevy_ids:
            cur.execute(
                """SELECT workout_external_id, exercise_title FROM lift_set
                WHERE athlete_id=%s AND source='hevy' AND workout_external_id=ANY(%s)""",
                (athlete, hevy_ids),
            )
            for row in cur.fetchall():
                titles.setdefault(row["workout_external_id"], set()).add(
                    row["exercise_title"]
                )

    library = exercise_library.load() if concerns else {}

    with store.locked() as (root, replace):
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
            replace(root)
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
    store = StateStore(db, athlete)
    with store.locked() as (root, replace):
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

        for prefix in (
            ("post:", "morning:")
            if (phase == "morning" or late_morning)
            else ("post:",)
        ):
            event = state["outbox"].get(prefix + sid)
            if event and event.get("status") == "pending":
                event["status"] = "expired"
                event["answered_in_app"] = reply_key

        state["processed_replies"][reply_key] = sid
        root[post_workout_review.STATE_KEY] = state
        replace(root)
        review_status = session["review_status"]

    return {
        "status": "recorded",
        "duplicate": False,
        "session_id": sid,
        "review_status": review_status,
        "recorded_at": now.isoformat(),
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
    store = StateStore(db, athlete)
    with store.locked() as (root, replace):
        bw = root.get(bodyweight.KEY)
        if not isinstance(bw, dict) or "entries" not in bw:
            bw = bodyweight.new_state(now, channel_id="app", user_id="app", cursor="0")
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
        replace(root)

    return {
        "status": "recorded",
        "duplicate": False,
        "local_date": day_str,
        "weight_lb": weight_lb,
        "weight_kg": weight_kg,
    }
