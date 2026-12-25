"""Durable, athlete-scoped Discord check-ins. No autonomous plan changes."""

import copy
import re
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

# Shared helpers live in trainer_core and discord_checkins; they are
# re-exported here so existing callers and tests keep their import paths.
from trainer.discord_checkins import (  # noqa: F401
    APP_SCOPE,
    STATE_KEY,
    DiscordAPI,
    enqueue,
    extract_feedback,
    identity,
    reconcile_event,
)
from trainer import exercise_library
from trainer.feedback_routing import (
    EFFORT_QUESTION,
    describe,
    message_time,
    route_message,
    routing,
)
from trainer.run_intensity import annotate_post_prompts
from trainer.trainer_core import (
    LIFT_SOURCES,
    UTC,
    approved,
    instant,
    is_lift_source,
    kind,
    lift_source_priority,
    overlaps,
    workout_effort,
    zone_at,
)
from trainer.injury_phases import workout_loads
from trainer.injury_taxonomy import CANONICAL_REGIONS, resolve_canonical_region
from trainer import state_store
from trainer.state_store import StateStore
from trainer.urgent_signs import STILL_STANDS, urgent_message, urgent_signs

# How long an urgent answer overrides ordinary acknowledgements.
URGENT_STANDS = timedelta(hours=24)
# A check-in stays open this long after the trainer first sees the workout.
PROMPT_WINDOW = timedelta(hours=48)
# Workouts that sync later than this (e.g. after a long phone upload gap) get no check-in.
MAX_SYNC_DELAY = timedelta(days=7)
# Past this delay the check-in says the workout synced late.
LATE_SYNC = timedelta(hours=24)
# A planned session with no synced workout is asked about until this long after the question became due.
MISSING_WINDOW = PROMPT_WINDOW
# A catch-up check-in lists at most this many workouts, then "and N more".
CATCH_UP_LISTED = 4
# Apple's effort score can reach PostgreSQL a little after the run itself, so a run
# without one waits this long after it ends before its check-in is queued.
SCORE_WAIT = timedelta(minutes=15)
# workout columns -> session["effort_scores"] names.
SCORE_FIELDS = (
    ("effort_score_estimated", "apple_estimate"),
    ("effort_score_user", "watch_rating"),
)
WEEKDAYS = {
    0: ("monday", "mon"),
    1: ("tuesday", "tue", "tues"),
    2: ("wednesday", "wed"),
    3: ("thursday", "thu", "thur", "thurs"),
    4: ("friday", "fri"),
    5: ("saturday", "sat"),
    6: ("sunday", "sun"),
}


def seen_at(session):
    """When a check-in became possible: the workout end, or its later sync.

    Legacy sessions without discovered_at keep the end-time clock.
    """
    end = instant(session["end_time"])
    return (
        max(end, instant(session["discovered_at"]))
        if session.get("discovered_at")
        else end
    )


def record_scores(session, row):
    """Save Apple's effort scores from a workout row; a later row without one never clears it."""
    found = {
        name: float(row[column])
        for column, name in SCORE_FIELDS
        if row.get(column) is not None
    }
    if found:
        session.setdefault("effort_scores", {}).update(found)


def refresh_scores(state, rows):
    """Scores that synced after a session was discovered, matched by workout alias."""
    for row in rows:
        alias = f"{row['source']}:{row['external_id']}"
        for s in state["sessions"].values():
            if alias in s.get("aliases", []):
                record_scores(s, row)


def has_score(session):
    return bool(session.get("effort_scores"))


def awaiting_score(session, now):
    """A just-finished run may still be waiting for Apple's score to sync."""
    return (
        session["kind"] == "run"
        and not has_score(session)
        and now - instant(session["end_time"]) < SCORE_WAIT
    )


def rating(session, subject=None):
    """'Apple rated this run 6/10.' for a session with Apple's score, else None."""
    effort = workout_effort({"effort_scores": session.get("effort_scores")})
    if not effort:
        return None
    subject = subject or f"this {session['kind']}"
    if effort["source"] == "watch_rating":
        text = f"You rated {subject} {effort['value']:g}/10 on your Watch"
        estimate = effort["apple_estimate"]
        if estimate is not None and estimate != effort["value"]:
            text += f"; Apple estimated {estimate:g}"
        return text + "."
    return f"Apple rated {subject} {effort['value']:g}/10."


def previous_approved(state):
    """The approved week just before the current one (weeks are keyed by ISO start date)."""
    current = state.get("current_approved_coaching_week")
    earlier = [
        k
        for k, v in state.get("approved_coaching_weeks", {}).items()
        if current and k < current and v.get("status") == "approved"
    ]
    return state["approved_coaching_weeks"][max(earlier)] if earlier else {}


def planned_runs(approval):
    from trainer.running_workout_delivery import validate_document

    doc = approval.get("implementation_state", {}).get("watch_running_workouts")
    return validate_document(doc, approval)["workouts"] if doc else []


def new_state(now, user_id, channel_id, cursor):
    return {
        "version": 1,
        "enabled_at": now.isoformat(),
        "user_id": str(user_id),
        "channel_id": str(channel_id),
        "cursor": str(cursor or "0"),
        "quiet_start": 22,
        "quiet_end": 8,
        "morning_schedule": {
            "weekday": "05:30",
            "weekend": "06:00",
            "weekday_deadline": "09:00",
        },
        "sessions": {},
        "outbox": {},
        "processed_replies": {},
    }


def discover(state, rows, approval, now):
    enabled = instant(state["enabled_at"])
    sessions = state["sessions"]
    for row in sorted(
        rows,
        key=lambda x: (lift_source_priority(x["source"]), instant(x["start_time"])),
    ):
        category = kind(row)
        end = instant(row["end_time"])
        if not category or end < enabled or end > now or now - end > MAX_SYNC_DELAY:
            continue
        alias = f"{row['source']}:{row['external_id']}"
        payload = {
            k: str(row[k]) if isinstance(row.get(k), datetime) else row.get(k)
            for k in (
                "start_time",
                "end_time",
                "duration_min",
                "avg_heart_rate_bpm",
                "notes",
                "source",
                "external_id",
            )
        }
        payload["duration_min"] = float(row["duration_min"])
        if payload.get("avg_heart_rate_bpm") is not None:
            payload["avg_heart_rate_bpm"] = float(payload["avg_heart_rate_bpm"])
        payload["kind"] = category
        existing = next(
            (
                s
                for s in sessions.values()
                if alias in s.get("aliases", [])
                or (s.get("kind") in ("run", "lift") and overlaps(s, payload))
            ),
            None,
        )
        if existing:
            if alias not in existing["aliases"]:
                existing["aliases"].append(alias)
            if is_lift_source(row["source"]) and (
                existing.get("source") != "opentrainer"
                or row["source"] == "opentrainer"
            ):
                existing.update(payload)
            record_scores(existing, row)
            continue
        # Give Hevy time to supply the canonical lift; later arrivals still merge by overlap.
        if (
            category == "lift"
            and row["source"] == "apple_health"
            and now - end < timedelta(minutes=90)
        ):
            continue
        sid = identity(alias)
        zone = zone_at(approval, instant(row["start_time"]))
        local_day = str(instant(row["start_time"]).astimezone(ZoneInfo(zone)).date())
        sessions[sid] = {
            **payload,
            "id": sid,
            "aliases": [alias],
            "timezone": zone,
            "local_day": local_day,
            "feedback": [],
            "review_status": "awaiting_post_workout_feedback",
            "discovered_at": now.isoformat(),
        }
        record_scores(sessions[sid], row)
        if category == "run":
            matches = [
                r
                for r in planned_runs(approval)
                if str(
                    instant(row["start_time"])
                    .astimezone(ZoneInfo(r["timezone"]))
                    .date()
                )
                == str(
                    instant(r["scheduled_at"])
                    .astimezone(ZoneInfo(r["timezone"]))
                    .date()
                )
            ]
            if len(matches) == 1:
                run = matches[0]
                sessions[sid]["planned_run"] = run
                sessions[sid]["approval_id"] = approval["approval_id"]


def session_label(session):
    return f"{session['local_day']} {'run' if session['kind'] == 'run' else 'lift'}"


def next_morning(session, state=None):
    """Next calendar morning, with explicit local weekday/weekend preferences."""
    local = instant(session["end_time"]).astimezone(ZoneInfo(session["timezone"]))
    day = local.date() + timedelta(days=1)
    schedule = (state or {}).get("morning_schedule", {})
    default = f"{(state or {}).get('morning_hour', 9):02d}:00"
    clock = schedule.get("weekend" if day.weekday() >= 5 else "weekday", default)
    hour, minute = map(int, clock.split(":"))
    zone = ZoneInfo(session.get("morning_timezone", session["timezone"]))
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=zone)


def morning_expiry(session, state):
    due = next_morning(session, state)
    deadline = state.get("morning_schedule", {}).get("weekday_deadline")
    if due.weekday() < 5 and deadline:
        hour, minute = map(int, deadline.split(":"))
        return due.replace(hour=hour, minute=minute)
    return due.replace(hour=state.get("quiet_start", 22), minute=0)


PHASE_NOTE = {
    "protect": "still in its protect phase",
    "reintroduce": "in its reintroduce phase (reduced load)",
    "rebuild": "in its rebuild phase",
}
PHASE_ASK = {
    "protect": "How did it feel during and after, and at rest since (pain 0–10)?",
    "reintroduce": "How did it feel during and after (pain 0–10), and did you keep the load reduced?",
    "rebuild": "How did it feel during and after (pain 0–10)?",
}


def concern_part(concern):
    """'left elbow': canonical anatomy only; clinical notes never become prompt text."""
    region = resolve_canonical_region(
        str(concern.get("canonical_region") or concern.get("region") or "")
    )
    name = CANONICAL_REGIONS.get(region, "injured area")
    noun = re.sub(r"\s*\(.*\)| joint$", "", name.lower()).strip()
    side = concern.get("side")
    return (side + " " if side in ("left", "right") else "") + noun


def has_hevy(session):
    prefixes = tuple(f"{src}:" for src in LIFT_SOURCES)
    return any(a.startswith(prefixes) for a in session.get("aliases", []))


def part_mentioned(part, text):
    """True when the reply names the body part ('ankle' for 'right ankle')."""
    words = [w for w in re.findall(r"[a-z]+", part) if w not in ("left", "right")]
    return any(re.search(rf"\b{w}", text, re.I) for w in words)


def session_titles(session, titles):
    """Structured lift exercise titles for a session, from its opentrainer:<id>/hevy:<id> aliases."""
    prefixes = tuple(f"{src}:" for src in LIFT_SOURCES)
    found = set()
    for a in session.get("aliases", []):
        if not a.startswith(prefixes):
            continue
        src, wid = a.split(":", 1)
        for t in (titles or {}).get((src, wid), ()) or (titles or {}).get(wid, ()):
            found.add(t)
    return found


def loaded_concerns(session, concerns, titles, library):
    """Tracked concerns this workout loaded, snapshotted with their phase.

    Runs count through the library's running entries; lifts through their Hevy
    exercises. A lift with no Hevy exercises loads nothing we can see.
    """
    result = []
    index = exercise_library.name_index(library) if concerns else {}
    for c in concerns:
        if c.get("status") != "active" or c.get("phase") not in PHASE_NOTE:
            continue
        loads = workout_loads(
            c, session["kind"], session_titles(session, titles), library, index
        )
        if loads:
            result.append(
                {
                    "concern_id": c["id"],
                    "part": concern_part(c),
                    "phase": c["phase"],
                    "pain_limit": c.get("pain_limit"),
                    "loaded_exercises": loads,
                }
            )
    return result


def tracked_parts(sessions):
    parts = []
    for s in sessions:
        for t in s.get("tracked_concerns") or ():
            if t["part"] not in parts:
                parts.append(t["part"])
    return parts


def concern_question(session, library, effort_asked=True):
    """Phase-worded injury questions for the tracked concerns this workout loaded."""
    lines = []
    for t in session.get("tracked_concerns") or ():
        line = f"Your {t['part']} is {PHASE_NOTE[t['phase']]}"
        if session["kind"] != "run":
            names = [
                library.get(x, {}).get("hevy_name", x) for x in t["loaded_exercises"]
            ]
            line += f", and this lift included {' and '.join(names)}"
        lines.append(line + ". " + PHASE_ASK[t["phase"]])
    if lines and effort_asked:
        lines.append("Label pain separately from effort.")
    return " ".join(lines)


def needs_morning(session):
    """The morning check happens only when the workout loaded a tracked concern."""
    return bool(session.get("tracked_concerns"))


def drop_scored_followups(state):
    """Remove the effort follow-up from an unsent acknowledgement once Apple's score synced."""
    for e in state["outbox"].values():
        s = state["sessions"].get(e.get("effort_followup_for")) or {}
        if e.get("status") == "pending" and has_score(s):
            e["content"] = re.sub(
                r"(?: For [^:]*:)?" + re.escape(EFFORT_QUESTION), "", e["content"]
            )
            e.pop("effort_followup_for")


def post_content(s, state, now, library):
    """The single post-workout check-in. With Apple's score it states it instead of asking effort."""
    parts = tracked_parts([s])
    line = f"Your {session_label(s)} came through: {s['duration_min']:.0f} minutes recorded."
    if seen_at(s) - instant(s["end_time"]) > LATE_SYNC:
        line += " It only just synced, so answer as best you remember."
    run = s.get("planned_run")
    if run:
        total = (
            run["warmup_seconds"]
            + run["cooldown_seconds"]
            + sum(
                (x["work_seconds"] + x["recovery_seconds"]) * x["repetitions"]
                for x in run["intervals"]
            )
        )
        line += f" The approved walk/jog session was {total / 60:g} minutes. Duration alone doesn't confirm the intervals."
    rated = rating(s)
    if rated:
        line += " " + rated
    questions = [] if rated else ["How hard did it feel (effort 0–10)?"]
    if s["kind"] == "lift":
        questions.append("Anything you changed or skipped?")
    asked = concern_question(s, library, effort_asked=not rated)
    if asked:
        questions.append(asked)
        if now >= next_morning(s, state):
            questions.append(
                f"Since this synced late, how {'does' if len(parts) == 1 else 'do'} your {' and '.join(parts)} feel this morning too?"
            )
    if rated:
        questions.append(
            "Any other soreness or symptoms, or anything else worth noting?"
            if asked
            else "Any soreness or symptoms, or anything else worth noting?"
        )
    if s.get("notes"):
        line += f" Logged note/title: {s['notes'][:250]}"
    return (
        line
        + "\n\n"
        + " ".join(questions)
        + "\nReply to this message; a short natural-language answer is enough."
    )


def prompts(
    state, rows, approval, now, concerns=(), previous=None, titles=None, library=None
):
    """Queue event-driven prompts, not daily generic briefings.

    previous is the prior approved week, so its last sessions are still asked about after rollover.
    concerns are the tracker's active concerns; titles maps Hevy workout ids to exercise titles.
    Injury questions and the morning check cover only tracked concerns the workout loaded.
    """
    if library is None:
        library = exercise_library.load() if concerns else {}
    drop_scored_followups(state)
    for sid, s in state["sessions"].items():
        if s["kind"] not in ("run", "lift") or now - seen_at(s) > PROMPT_WINDOW:
            continue
        if "tracked_concerns" not in s:
            found = loaded_concerns(s, concerns, titles, library)
            # A lift Hevy hasn't supplied yet: check again once its exercises merge in,
            # so a late Hevy sync still gets the morning check for what it loaded.
            if s["kind"] == "run" or found or has_hevy(s):
                s["tracked_concerns"] = found
        parts = tracked_parts([s])
        # A flight may change the next morning's zone after the workout.
        following_day = str(
            instant(s["end_time"]).astimezone(ZoneInfo(s["timezone"])).date()
            + timedelta(days=1)
        )
        schedule = (
            approval.get("implementation_state", {})
            .get("publication_receipt", {})
            .get("schedule", [])
        )
        s["morning_timezone"] = next(
            (
                d["zone"]
                for d in schedule
                if d.get("date") == following_day and d.get("zone")
            ),
            s["timezone"],
        )
        post_key = f"post:{sid}"
        post = state["outbox"].get(post_key)
        if post is None and not awaiting_score(s, now):
            enqueue(state, post_key, post_content(s, state, now, library), sid, "post")
            state["outbox"][post_key]["effort_scored"] = has_score(s)
            if needs_morning(s) and now >= next_morning(s, state):
                s["morning_combined_with_post"] = True
        elif (
            post
            and post["status"] == "pending"
            and has_score(s)
            and not post.get("effort_scored")
        ):
            # Apple's score synced after the check-in was queued but before it went out.
            content = post_content(s, state, now, library)
            sentence = (s.get("intensity_check") or {}).get("heads_up")
            if sentence and post.get("intensity_checked"):
                head, sep, tail = content.partition("\n\n")
                content = head + " " + sentence + sep + tail
            post.update(content=content[:1900], effort_scored=True)
        if needs_morning(s) and not s.get("morning_combined_with_post"):
            post = state["outbox"].get(post_key, {})
            while post.get("status") == "combined":
                post = state["outbox"].get(post.get("combined_into"), {})
            if post.get("status") != "sent" or not post.get("sent_at"):
                continue
            # Never send a post-run prompt and morning prompt in the same batch.
            if (
                instant(post["sent_at"])
                .astimezone(next_morning(s, state).tzinfo)
                .date()
                >= next_morning(s, state).date()
            ):
                s["morning_combined_with_post"] = True
                continue
            if (
                now >= next_morning(s, state)
                and now.astimezone(next_morning(s, state).tzinfo).date()
                == next_morning(s, state).date()
            ):
                verb = "does" if len(parts) == 1 else "do"
                enqueue(
                    state,
                    f"morning:{sid}",
                    f"Morning check after your {session_label(s)}: how {verb} your {' and '.join(parts)} feel this morning compared with before the {s['kind']} (pain 0–10)? Is anything worse?\nReply here; this helps review the next session. No progression or injury phase change is made without your OK.",
                    sid,
                    "morning",
                )
                event = state["outbox"][f"morning:{sid}"]
                event.update(
                    not_before=next_morning(s, state).isoformat(),
                    expires_at=morning_expiry(s, state).isoformat(),
                )
    for week in (previous, approval):
        queue_missing(state, rows, week or {}, now)
    drop_unplanned_missing(state, (previous, approval))


def observed(state, rows, zone, local_day, category):
    """A workout of this kind started on this local day: synced rows, or sessions already discovered."""
    # Even Apple-only lifts in the Hevy grace period count as observed, avoiding false reminders.

    def on_day(w):
        return str(instant(w["start_time"]).astimezone(zone).date()) == local_day

    return any(kind(w) == category and on_day(w) for w in rows) or any(
        x.get("kind") == category and x.get("start_time") and on_day(x)
        for x in state["sessions"].values()
    )


def published_receipt(approval):
    """The week's publication receipt, or None unless it belongs to this approval."""
    receipt = approval.get("implementation_state", {}).get("publication_receipt", {})
    if receipt and receipt.get("approval_id") == approval.get("approval_id"):
        return receipt
    return None


def tracked_days(approval):
    """The week's published run/lift sessions that get a missing-workout question, with their kind."""
    receipt = published_receipt(approval)
    if not receipt:
        return []
    days = []
    for day in receipt.get("schedule", []):
        if day.get("track_completion") is False:
            continue
        if day.get("kind") and day["kind"] not in ("run", "lift"):
            continue
        if day.get("allDay") or not day.get("end"):
            continue
        days.append((day, day.get("kind") or ("lift" if day.get("routine") else "run")))
    return days


def drop_unplanned_missing(state, weeks):
    """Drop a waiting missing-workout question once no approved week still plans that session.

    weeks are the previous and current approved weeks. Nothing is dropped unless the
    current week has a matching publication receipt, so a missing or half-written
    approval can't clear questions.
    """
    if not published_receipt(weeks[-1] or {}):
        return
    planned = {
        (day["date"], category)
        for w in weeks
        for day, category in tracked_days(w or {})
    }
    for e in state["outbox"].values():
        s = state["sessions"].get(e.get("session_id")) or {}
        if (
            e.get("phase") == "missing"
            and e.get("proactive")
            and e["status"] == "pending"
            and s.get("kind") == "missing"
            and (s.get("local_day"), s.get("planned_kind")) not in planned
        ):
            e.update(status="expired", dropped="no_longer_planned")


def queue_missing(state, rows, approval, now):
    """Ask about a tracked planned session with no synced workout on the first job run after it's due."""
    # A queued question is dropped once its workout syncs, even after a republish or week rollover.
    for e in state["outbox"].values():
        s = state["sessions"].get(e.get("session_id")) or {}
        if (
            e.get("phase") == "missing"
            and e["status"] == "pending"
            and s.get("planned_kind")
            and observed(
                state, rows, ZoneInfo(s["timezone"]), s["local_day"], s["planned_kind"]
            )
        ):
            e.update(status="expired", dropped="workout_synced")
    for day, category in tracked_days(approval):
        zone = ZoneInfo(day["zone"])
        end = instant(day["date"] + "T" + day["end"])
        if end < instant(state["enabled_at"]):
            continue
        # Due 90 minutes after the session, and not before 8:30 p.m. that day. Job runs
        # are hours apart, so any later run may ask, even the next morning.
        evening = datetime.fromisoformat(day["date"]).replace(
            hour=20, minute=30, tzinfo=zone
        )
        due = max(end + timedelta(minutes=90), evening)
        if (
            now < due
            or now >= due + MISSING_WINDOW
            or observed(state, rows, zone, day["date"], category)
        ):
            continue
        # A republish makes a new approval_id, so match earlier questions by date and kind.
        if any(
            x.get("kind") == "missing"
            and x.get("local_day") == day["date"]
            and x.get("planned_kind") == category
            and f"missing:{key}" in state["outbox"]
            for key, x in state["sessions"].items()
        ):
            continue
        sid = identity(
            "missing:" + approval["approval_id"] + ":" + day["date"] + ":" + category
        )
        state["sessions"].setdefault(
            sid,
            {
                "id": sid,
                "kind": "missing",
                "local_day": day["date"],
                "timezone": day["zone"],
                "planned_kind": category,
                "feedback": [],
            },
        )
        if f"missing:{sid}" in state["outbox"]:
            continue
        weekday = date.fromisoformat(day["date"]).strftime("%A")
        title = (
            day["title"]
            if weekday.lower() in day["title"].lower()
            else f"{weekday}'s {day['title']}"
        )
        enqueue(
            state,
            f"missing:{sid}",
            f"I don't have a synced workout for {title}. Did you train, move it, or skip it—or is it still syncing?\nReply to this message. Missing data isn't a missed workout, and I won't change the schedule from silence.",
            sid,
            "missing",
        )
        state["outbox"][f"missing:{sid}"]["expires_at"] = (
            due + MISSING_WINDOW
        ).isoformat()


def urgent_reply(state, msg, urgent, now):
    """Save an urgent reply as usual, but answer only with what to do about it.

    Works for any message in the channel, matched to a check-in or not. The usual
    acknowledgements would ask for effort or say the program is unchanged.
    """
    mid = str(msg["id"])
    if not route_message(state, msg, now, consume_replies):
        consume_replies(state, [{**msg, "_routed": True}], now)
    if mid not in state["processed_replies"]:
        # No check-in to save it on: keep it where `trainer replies` lists it.
        routing(state)["unassigned"][mid] = {
            "text": msg["content"][:4000],
            "message_at": message_time(msg, now).isoformat(),
            "reason": "urgent",
        }
        state["processed_replies"][mid] = "unassigned"
    key = "urgent:" + mid
    # Plain messages sent together share one acknowledgement.
    acks = {"ack:" + mid} | {
        g["ack_key"] for g in routing(state)["auto"] if mid in g["message_ids"]
    }
    for k in acks & set(state["outbox"]):
        if state["outbox"][k]["status"] == "pending":
            state["outbox"][k].update(status="combined", combined_into=key)
    queue_urgent(state, mid, urgent, now, reply_to=mid)


def queue_urgent(state, mid, urgent, now, reply_to=None):
    key = "urgent:" + mid
    enqueue(state, key, urgent_message(urgent), None, "urgent", reply_to, False)
    state["outbox"][key].update(urgent=True, queued_at=now.isoformat())


def urgent_in_app(notes, pain_scores=None):
    """{level, signs, message} for the app to show at once, or None.

    Reads only the athlete's own words and scores: the saved reply text also names
    concerns, and a concern called "chest tightness" scored 0 is not a symptom.
    """
    urgent = urgent_signs(notes, pain_scores)
    return urgent and {**urgent, "message": urgent_message(urgent)}


def record_urgent_in_app(state, reply_key, urgent, now):
    """Send the app's urgent answer to Discord too, when Discord is set up."""
    if urgent and state["channel_id"] != APP_SCOPE:
        queue_urgent(state, reply_key, urgent, now)


def keep_urgent_standing(state, now):
    """For a day after an urgent answer, acknowledgements repeat it and ask nothing."""
    if not any(
        e.get("urgent") and now - instant(e["queued_at"]) <= URGENT_STANDS
        for e in state["outbox"].values()
    ):
        return
    for k, e in state["outbox"].items():
        if k.startswith("ack:") and e["status"] == "pending":
            e["content"] = STILL_STANDS
            e.pop("effort_followup_for", None)


def consume_replies(state, messages, now):
    for msg in sorted(messages, key=lambda m: int(m["id"])):
        mid = str(msg["id"])
        if (
            msg.get("author", {}).get("bot")
            or str(msg.get("author", {}).get("id")) != state["user_id"]
        ):
            continue
        if mid in state["processed_replies"] or not msg.get("content", "").strip():
            continue
        if not msg.get("_routed"):
            urgent = urgent_signs(msg["content"])
            if urgent:
                urgent_reply(state, msg, urgent, now)
                continue
        # Plain (non-Reply) messages and 'wrong' undo: see feedback_routing.py.
        if route_message(state, msg, now, consume_replies):
            continue
        parent = str(msg.get("message_reference", {}).get("message_id", ""))
        target = next(
            (e for e in state["outbox"].values() if e.get("message_id") == parent), None
        )
        # Unrouted non-replies stop here: general coaching chat never becomes workout feedback by guesswork.
        if not target or not target.get("session_id"):
            continue
        if target.get("covers"):
            catch_up_reply(state, target, msg, now)
            continue
        sid = target["session_id"]
        session = state["sessions"][sid]
        if target["phase"] == "post" and answered_in_app(session):
            state["processed_replies"][mid] = sid
            continue
        bare_effort = target[
            "phase"
        ] == "post" and "What was your overall effort, from 0–10?" in target.get(
            "content", ""
        )
        feedback = {
            **extract_feedback(msg["content"], allow_bare_effort=bare_effort),
            "message_id": mid,
            "received_at": now.isoformat(),
            "phase": target["phase"],
        }
        # Phase evidence: which tracked concerns this answer was asked about.
        tracked = session.get("tracked_concerns") or []
        if tracked and target["phase"] in ("post", "morning"):
            feedback["concern_ids"] = [t["concern_id"] for t in tracked]
        session["feedback"].append(feedback)
        session["review_status"] = (
            "awaiting_next_morning_feedback"
            if needs_morning(session) and now < next_morning(session, state)
            else "ready_for_coach_review"
        )
        state["processed_replies"][mid] = sid
        if (
            needs_morning(session)
            and now >= next_morning(session, state)
            and re.search(r"\b(this morning|today)\b", msg["content"], re.I)
            and all(part_mentioned(p, msg["content"]) for p in tracked_parts([session]))
        ):
            session["morning_combined_with_post"] = True
            morning_event = state["outbox"].get("morning:" + sid)
            if morning_event and morning_event["status"] == "pending":
                morning_event["status"] = "expired"
        effort = feedback["effort_0_10"]
        line = f"Saved your feedback for the {session['local_day']} {session.get('planned_kind', session['kind'])}."
        if effort is not None:
            line += f" Effort recorded as {effort:g}/10."
            if session["kind"] == "run":
                expected_easy = (
                    "easy"
                    in (
                        session.get("planned_run", {}).get("instructions", "")
                        + " "
                        + session.get("planned_run", {}).get("title", "")
                    ).lower()
                )
                line += (
                    " That sounds like a low-effort session by your report."
                    if effort <= 3
                    else " That is more than the intended easy effort; flagging it for the next-session review."
                    if effort >= 6 and expected_easy
                    else " We will consider that effort alongside your symptom response."
                )
        if (
            needs_morning(session)
            and target["phase"] != "morning"
            and now < next_morning(session, state)
        ):
            line += f" I'll check your {' and '.join(tracked_parts([session]))} tomorrow morning before reviewing progression."
        elif session["kind"] == "run":
            line += " Your response is saved for review against the next run's conditions; it hasn't automatically cleared you to progress."
        else:
            line += " This will inform the next program review."
        rated = rating(session)
        if rated and target["phase"] == "post":
            # Apple's score stays the workout's effort; a reply is kept beside it.
            line += (
                f" {rated} I've recorded that as its effort."
                if effort is None
                else f" {rated} Both are kept."
            )
        follow_up = effort is None and target["phase"] == "post" and not rated
        if follow_up:
            line += EFFORT_QUESTION
        line += " Your approved program is unchanged."
        enqueue(state, f"ack:{mid}", line, sid, target["phase"], mid, False)
        if follow_up:
            state["outbox"][f"ack:{mid}"]["effort_followup_for"] = sid


def _or_list(items):
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + " or " + items[-1]


def catch_up_label(session):
    """Thu Nov 26 run, 35 min"""
    day = date.fromisoformat(session["local_day"])
    return f"{day:%a} {day:%b} {day.day} {session['kind']}, {float(session['duration_min']):.0f} min"


def upload_gap_alerted(root):
    """HealthKit upload gaps the athlete was alerted about, as (last upload, recovered at or None)."""
    alerts = (root or {}).get("sync_alerts_v1") or {}
    incidents = list((alerts.get("incidents") or {}).values()) + list(
        alerts.get("history") or []
    )
    return [
        (
            instant(i["last_success"]),
            instant(i["healthy_since"]) if i.get("healthy_since") else None,
        )
        for i in incidents
        if i.get("source") == "healthkit"
        and i.get("delivery") == "sent"
        and i.get("last_success")
    ]


def long_gaps(gaps, now):
    """Alerted gaps of at least two days; shorter ones aren't "a few days"."""
    return [(a, b) for a, b in gaps or () if (b or now) - a >= timedelta(days=2)]


def in_alerted_gap(gaps, moment):
    """True when the workout ended inside a gap the sync alert reported."""
    return any(
        start <= moment and (end is None or moment <= end) for start, end in gaps or ()
    )


def combine_catch_up(state, now, gaps=()):
    """Turn two or more unsent post-workout check-ins into one catch-up message.

    Combined entries stay in the outbox with status 'combined' so they are never
    re-queued; the catch-up entry carries the newest session as its session_id
    and every covered session in 'covers'. An unsent catch-up is rebuilt when
    more workouts arrive before it goes out, and a combined one is reopened when
    its workouts wait together again. When the catch-up for these workouts was
    already sent or dropped, each is asked on its own instead.
    """
    outbox = state["outbox"]
    for key, e in outbox.items():
        if key.startswith("catchup:") and e.get("status") in (
            "sent",
            "attempted",
            "uncertain",
        ):
            for sid in e.get("covers") or ():
                post = outbox.get("post:" + sid)
                if post and post.get("status") == "pending":
                    post.update(status="combined", combined_into=key)
    waiting = [
        (k, e)
        for k, e in outbox.items()
        if e.get("status") == "pending"
        and e.get("phase") == "post"
        and e.get("proactive")
        and (k.startswith("post:") or k.startswith("catchup:"))
    ]
    # deliver() runs after this: expire stale posts here so they never ride along in a catch-up.
    for k, e in list(waiting):
        if (
            k.startswith("post:")
            and now - seen_at(state["sessions"][e["session_id"]]) > PROMPT_WINDOW
        ):
            e["status"] = "expired"
            waiting.remove((k, e))
    sids = []
    for _, e in waiting:
        for sid in e.get("covers") or [e["session_id"]]:
            if sid in state["sessions"] and sid not in sids:
                sids.append(sid)
    if len(sids) < 2:
        return None
    sessions = sorted(
        (state["sessions"][x] for x in sids),
        key=lambda s: instant(s["end_time"]),
        reverse=True,
    )
    newest = sessions[0]
    key = "catchup:" + identity("|".join(sorted(sids)))
    existing = outbox.get(key)
    if existing and existing["status"] == "combined":
        existing["status"] = "pending"
        existing.pop("combined_into", None)
    elif existing and existing["status"] != "pending":
        return None
    shown = "\n".join(
        "- "
        + catch_up_label(s)
        + (f" ({rating(s, 'it')[:-1]})" if has_score(s) else "")
        for s in sessions[:CATCH_UP_LISTED]
    )
    if len(sessions) > CATCH_UP_LISTED:
        shown += f"\n- and {len(sessions) - CATCH_UP_LISTED} more"
    gap = in_alerted_gap(
        long_gaps(gaps, now), min(instant(s["end_time"]) for s in sessions)
    )
    intro = (
        "Your phone hadn't synced for a few days, so these workouts came through together:"
        if gap
        else "These workouts came through together:"
    )
    # Only tracked concerns these workouts loaded.
    joints = tracked_parts(sessions)
    # Effort is asked only for the newest listed workout without Apple's score.
    asked = next((s for s in sessions[:CATCH_UP_LISTED] if not has_score(s)), None)
    question = (
        (f"How hard did {describe(asked)} feel (effort 0–10)? " if asked else "")
        + (
            f"Did your {_or_list(joints)} bother you during or after any of them "
            "(pain 0–10)? If so, which workout, and how do they feel today? "
            if joints
            else ""
        )
        + ("" if asked else "Any other soreness or symptoms? ")
        + "Did anything else happen since your last check-in, like extra, skipped or unrecorded sessions? "
        + (
            "If you give pain scores, label them separately from effort."
            if joints and asked
            else ""
        )
    ).strip()
    heads_ups = "".join(
        f" For {describe(s)}: {s['intensity_check']['heads_up']}"
        for s in sessions
        if (s.get("intensity_check") or {}).get("heads_up")
    )
    content = (
        f"{intro}\n{shown}{chr(10) + heads_ups.strip() if heads_ups else ''}\n\n{question}\nReply to this message; a short natural-language "
        "answer is enough."
    )
    enqueue(state, key, content, newest["id"], "post")
    if outbox[key]["status"] == "pending":
        # Rebuilt while unsent, so a score that synced since is shown, not asked.
        outbox[key]["content"] = content[:1900]
        outbox[key]["effort_asked_for"] = asked["id"] if asked else None
    outbox[key]["covers"] = [s["id"] for s in sessions]
    for k, e in waiting:
        if k != key:
            e.update(status="combined", combined_into=key)
    return key


def answered_in_app(session):
    """The athlete already answered this workout's check-in in the phone app."""
    return any(f.get("source") == "ios_app" for f in session.get("feedback") or ())


def release_catch_up(state, key, reply_key):
    """Drop an unsent catch-up the app answered; its other workouts are asked again."""
    catch_up = state["outbox"][key]
    catch_up.update(status="expired", answered_in_app=reply_key)
    for sid in catch_up.get("covers") or ():
        post = state["outbox"].get("post:" + sid)
        if post and post.get("status") == "combined":
            post["status"] = "pending"
            post.pop("combined_into", None)


def answer_in_app(state, sid, prefixes, reply_key):
    """Stop Discord asking about a check-in the athlete answered in the app."""
    for prefix in prefixes:
        event = state["outbox"].get(prefix + sid)
        if event and event.get("status") in ("pending", "combined"):
            event.update(status="expired", answered_in_app=reply_key)
    for key, event in list(state["outbox"].items()):
        if (
            key.startswith("catchup:")
            and event.get("status") == "pending"
            and sid in (event.get("covers") or ())
        ):
            release_catch_up(state, key, reply_key)


def catch_up_efforts(text, sessions, newest):
    """Labelled effort per workout: a clause naming one workout's day goes to it, others to the newest.

    Unlabelled numbers are ignored, as for every multi-question prompt, so a
    pain score is never saved as effort.
    """
    result = {}
    for sentence in re.split(r"[.;\n]+", text):
        target = newest  # comma clauses keep the workout named earlier in the sentence
        for clause in sentence.split(","):
            lower = clause.lower()
            named = [
                s
                for s in sessions
                if any(
                    re.search(rf"\b{w}\b", lower)
                    for w in WEEKDAYS[date.fromisoformat(s["local_day"]).weekday()]
                )
            ]
            if len(named) > 1:
                named = [s for s in named if s["kind"] in lower]
            if len(named) > 1:
                target = None  # ambiguous until another day is named
                continue
            if named:
                target = named[0]
            effort = extract_feedback(clause, allow_bare_effort=False)["effort_0_10"]
            if target and effort is not None and target["id"] not in result:
                result[target["id"]] = effort
    return result


def catch_up_reply(state, target, msg, now):
    """One answer to a catch-up check-in is saved on every workout it covered."""
    mid = str(msg["id"])
    newest = state["sessions"][target["session_id"]]
    sessions = [
        state["sessions"][x]
        for x in target["covers"]
        if x in state["sessions"] and not answered_in_app(state["sessions"][x])
    ]
    if not sessions:
        state["processed_replies"][mid] = newest["id"]
        return
    # Unlabelled effort goes to the workout the check-in asked about; older
    # catch-ups asked about the newest.
    asked = state["sessions"].get(target.get("effort_asked_for", newest["id"]))
    default = asked or newest
    if answered_in_app(default):
        asked = default = None
    covered = [state["sessions"][x] for x in target["covers"] if x in state["sessions"]]
    unanswered = {s["id"] for s in sessions}
    efforts = {
        sid: effort
        for sid, effort in catch_up_efforts(msg["content"], covered, default).items()
        if sid in unanswered
    }
    for s in sessions:
        entry = {
            **extract_feedback(msg["content"], allow_bare_effort=False),
            "effort_0_10": efforts.get(s["id"]),
            "message_id": mid,
            "received_at": now.isoformat(),
            "phase": "post",
            "catch_up": list(target["covers"]),
        }
        if s.get("tracked_concerns"):
            entry["concern_ids"] = [t["concern_id"] for t in s["tracked_concerns"]]
        s["feedback"].append(entry)
        late = needs_morning(s) and now >= next_morning(s, state)
        s["review_status"] = (
            "awaiting_next_morning_feedback"
            if needs_morning(s) and not late
            else "ready_for_coach_review"
        )
        if late:
            # The catch-up already asked how the joints feel today.
            s["morning_combined_with_post"] = True
            morning = state["outbox"].get("morning:" + s["id"])
            if morning and morning["status"] == "pending":
                morning["status"] = "expired"
    state["processed_replies"][mid] = newest["id"]
    listed = "; ".join(catch_up_label(s) for s in sessions[:CATCH_UP_LISTED])
    if len(sessions) > CATCH_UP_LISTED:
        listed += f"; and {len(sessions) - CATCH_UP_LISTED} more"
    line = (
        f"Saved your feedback for {describe(sessions[0])}."
        if len(sessions) == 1
        else f"Saved your feedback for the {len(sessions)} workouts ({listed})."
    )
    for s in sessions:
        if efforts.get(s["id"]) is not None:
            line += f" Effort recorded as {efforts[s['id']]:g}/10 for {describe(s)}."
    line += " It will inform the next program review; nothing is cleared to progress automatically."
    # Apple's score answers effort, so it is never asked again.
    follow_up = asked and efforts.get(asked["id"]) is None and not has_score(asked)
    if follow_up:
        line += f" For {describe(asked)}:" + EFFORT_QUESTION
    line += " Your approved program is unchanged."
    # A bare "6" answering the follow-up belongs to the workout it asked about.
    sid = asked["id"] if follow_up else sessions[0]["id"]
    enqueue(state, f"ack:{mid}", line, sid, "post", mid, False)
    if follow_up:
        state["outbox"][f"ack:{mid}"]["effort_followup_for"] = asked["id"]


class ReviewStore:
    def __init__(self, db, athlete):
        self.db, self.athlete = db, athlete
        self.loaded = None

    def load(self):
        root = StateStore(self.db, self.athlete).review_root()
        self.loaded = copy.deepcopy(root.get(STATE_KEY))
        return root

    def save(self, state):
        # Only this key changes, and what others wrote to it since load is kept.
        StateStore(self.db, self.athlete).save_merged(STATE_KEY, self.loaded, state)
        self.loaded = copy.deepcopy(state)

    def active_concerns(self):
        """Active concerns from the injury phase tracker (not injury_signal rows)."""
        with self.db.get_cursor() as c:
            return state_store.active_concerns(c, self.athlete)

    def exercise_titles(self, external_ids):
        """Lift workout id -> exercise titles, to match lifts against tracked concerns."""
        with self.db.get_cursor() as c:
            c.execute(
                """SELECT source, workout_external_id, exercise_title FROM lift_set
                WHERE athlete_id=%s AND source=ANY(%s) AND workout_external_id=ANY(%s)""",
                (self.athlete, list(LIFT_SOURCES), list(external_ids)),
            )
            result = {}
            for row in c.fetchall():
                wid = row["workout_external_id"]
                src = row.get("source")
                result.setdefault(wid, set()).add(row["exercise_title"])
                if src:
                    result.setdefault((src, wid), set()).add(row["exercise_title"])
            return result

    def workouts(self, now):
        with self.db.get_cursor() as c:
            c.execute(
                """SELECT source,external_id,workout_type,start_time,end_time,duration_min,
                         avg_heart_rate_bpm,effort_score_estimated,effort_score_user,notes
                         FROM workout WHERE athlete_id=%s
                         AND end_time >= %s AND end_time <= %s ORDER BY start_time""",
                (self.athlete, now - MAX_SYNC_DELAY, now),
            )
            return c.fetchall()


def quiet(state, zone, now):
    hour = now.astimezone(ZoneInfo(zone)).hour
    return hour >= state["quiet_start"] or hour < state["quiet_end"]


def deliver(state, api, store, now, zone):
    sent = 0
    unresolved = 0
    # An urgent answer goes out first, whatever the hour and however many are waiting.
    queue = sorted(state["outbox"].items(), key=lambda x: not x[1].get("urgent"))
    for key, e in queue:
        if e["status"] in ("sent", "combined"):
            continue
        # Stale unanswered prompts should never be delivered days later after an outage.
        if e.get("proactive") and e.get("session_id"):
            s = state["sessions"][e["session_id"]]
            if (
                s["kind"] in ("run", "lift")
                and now - seen_at(s) > PROMPT_WINDOW
                and e["status"] == "pending"
            ):
                e["status"] = "expired"
                store.save(state)
                continue
        if e["status"] == "expired":
            continue
        if e.get("proactive") and e.get("phase") == "missing":
            # Legacy questions without expires_at keep the same-day rule.
            stale = (
                now >= instant(e["expires_at"])
                if e.get("expires_at")
                else state["sessions"][e["session_id"]]["local_day"]
                != str(now.astimezone(ZoneInfo(zone)).date())
            )
            if stale and e["status"] == "pending":
                e["status"] = "expired"
                store.save(state)
                continue
        morning_window = (
            e.get("phase") == "morning" and e.get("not_before") and e.get("expires_at")
        )
        if morning_window:
            if now < instant(e["not_before"]):
                continue
            if now >= instant(e["expires_at"]) and e["status"] == "pending":
                e["status"] = "expired"
                store.save(state)
                continue
        # The explicitly requested morning window is the only proactive quiet-hour exception.
        # Acknowledgements to morning replies can be returned in that same window.
        morning_reply = (
            not e.get("proactive", True)
            and e.get("phase") == "morning"
            and any(
                x.get("phase") == "morning"
                and x.get("session_id") == e.get("session_id")
                and x.get("not_before")
                and x.get("expires_at")
                and instant(x["not_before"]) <= now < instant(x["expires_at"])
                for x in state["outbox"].values()
            )
        )
        if (
            quiet(state, zone, now)
            and not morning_window
            and not morning_reply
            and not e.get("urgent")
        ):
            continue
        if e["status"] in ("attempted", "uncertain"):
            if reconcile_event(e, api):
                store.save(state)
            else:
                e["status"] = "uncertain"
                store.save(state)
                unresolved += 1
            continue
        if sent >= 3 and not e.get("urgent"):
            break
        # Persist the attempt BEFORE POST. Crashes/timeouts reconcile from history and never blindly resend.
        e.update(
            status="attempted",
            history_after=state["cursor"],
            attempted_at=now.isoformat(),
        )
        store.save(state)
        if e["status"] == "expired":
            continue
        answered = next(
            (
                post["answered_in_app"]
                for x in e.get("covers") or ()
                if (post := state["outbox"].get("post:" + x))
                and post.get("answered_in_app")
            ),
            None,
        )
        if answered:
            release_catch_up(state, key, answered)
            store.save(state)
            continue
        try:
            message = api.send(e)
        except RuntimeError as exc:
            if str(exc) in (
                "discord_http_429",
                "discord_http_500",
                "discord_http_502",
                "discord_http_503",
            ):
                # 5xx can be ambiguous too; only a definite rate-limit rejection is safe to retry.
                e["status"] = (
                    "pending" if str(exc) == "discord_http_429" else "uncertain"
                )
            else:
                e["status"] = "uncertain"
            store.save(state)
            raise
        except Exception:
            e["status"] = "uncertain"
            store.save(state)
            raise
        e.update(status="sent", message_id=message["id"], sent_at=message["timestamp"])
        store.save(state)
        sent += 1
    return {"sent": sent, "uncertain": unresolved}


def tick(store, api, now=None, dry_run=False):
    now = now or datetime.now(UTC)
    root = store.load()
    state = root.get(STATE_KEY)
    if not state or state["channel_id"] == APP_SCOPE:
        return {"status": "not_initialized"}
    if state["channel_id"] != api.channel or state["user_id"] != api.user:
        raise ValueError("discord_scope_mismatch")
    api.check()
    messages = api.messages(state["cursor"])
    # Recover message IDs before routing replies; otherwise a reply to a lost receipt
    # could be skipped permanently when the channel cursor advances.
    for event in state["outbox"].values():
        if event["status"] in ("attempted", "uncertain"):
            reconcile_event(event, api)
    rows = store.workouts(now)
    # Scores that synced since the last run, before replies are acknowledged.
    refresh_scores(state, rows)
    consume_replies(state, messages, now)
    keep_urgent_standing(state, now)
    if messages:
        state["cursor"] = str(max(int(m["id"]) for m in messages))
    approval = approved(root)
    concerns = store.active_concerns()
    discover(state, rows, approval, now)
    lift_prefixes = tuple(f"{src}:" for src in LIFT_SOURCES)
    hevy_ids = sorted(
        a.split(":", 1)[1]
        for s in state["sessions"].values()
        if "tracked_concerns" not in s
        and s.get("kind") == "lift"
        and now - seen_at(s) <= PROMPT_WINDOW
        for a in s.get("aliases", [])
        if a.startswith(lift_prefixes)
    )
    titles = store.exercise_titles(hevy_ids) if concerns and hevy_ids else {}
    prompts(state, rows, approval, now, concerns, previous_approved(root), titles)
    # Optional run-intensity heads-up on pending post-run check-ins; off unless enabled (docs/POST_WORKOUT_REVIEWS.md).
    annotate_post_prompts(state, store, now)
    # Last, so check-ins that would go out together become one message.
    combine_catch_up(state, now, upload_gap_alerted(root))
    if dry_run:
        return {
            "status": "dry_run",
            "sessions": len(state["sessions"]),
            "pending": sum(e["status"] == "pending" for e in state["outbox"].values()),
        }
    store.save(state)
    result = deliver(state, api, store, now, zone_at(approval, now))
    return {
        "status": "attention_required" if result["uncertain"] else "completed",
        **result,
    }
