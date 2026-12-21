"""Deterministic publication ledger for the coaching session + the connected Calendar tool.

The coaching session proposes the program and the athlete approves it; this ledger only
records and checks what was approved.

No coaching decisions, Calendar credentials, background publisher, or external I/O.
A fresh connector snapshot is evidence of readback, not cryptographic authorization.
"""

import copy
from datetime import date, datetime, time, timedelta, timezone
from html import unescape
from html.parser import HTMLParser
import re
from zoneinfo import ZoneInfo
from trainer.trainer_metrics import digest
from trainer.state_store import StateStore

KEY = "coaching_publication_v1"
KINDS = {"run", "lift", "walk", "hike", "recovery", "travel", "review", "mobility"}
TRACKED_KINDS = ("run", "lift")
UTC = timezone.utc
SNAPSHOT_MAX_AGE = timedelta(minutes=5)


class PublicationError(ValueError):
    pass


# Descriptions are plain text with real newlines: Apple Calendar on the
# phone and the Mac drops HTML tags without breaking lines, so <p>/<br> run together.
HTML_TAG = re.compile(
    r"</?(p|br|div|li|ul|ol|b|i|u|strong|em|a|span|h[1-6])(?=[\s/>])[^<>\n]*>", re.I
)


def description_is_html(value):
    return bool(HTML_TAG.search(value or ""))


def description_text(value):
    """Compare descriptions line by line: only line endings and trailing spaces are noise.

    Line breaks, blank lines and HTML-vs-text are part of the prescription's layout,
    so a change to any of them is a change to publish.
    """
    lines = (value or "").replace("\r\n", "\n").replace("\r", "\n").split("\n")
    return "\n".join(line.rstrip() for line in lines).strip("\n")


class PlainText(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts = []

    def handle_data(self, data):
        self.parts.append(data)

    def handle_starttag(self, tag, attrs):
        if tag in ("p", "br", "li", "div"):
            self.parts.append(" ")

    def handle_endtag(self, tag):
        if tag in ("p", "li", "div"):
            self.parts.append(" ")


def legacy_plain(value):
    """Legacy description form, only to recognise hashes saved in older formats."""
    parser = PlainText()
    parser.feed(value or "")
    return " ".join(unescape("".join(parser.parts)).split())


def aware(value):
    moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if moment.tzinfo is None:
        raise PublicationError("aware_time_required")
    return moment


def canonical_event(event, legacy=False):
    """Only compare fields managed by training, never attendees or unrelated metadata."""

    def boundary(value):
        if isinstance(value, str):
            if (
                "T" in value
                and value.split("T", 1)[1] != "00:00:00"
                and not (value.endswith("Z") or re.search(r"[+-]\d\d:\d\d$", value))
            ):
                raise PublicationError("aware_time_required")
            return (
                ("time", aware(value).astimezone(UTC).isoformat())
                if "T" in value
                and (value.endswith("Z") or re.search(r"[+-]\d\d:\d\d$", value))
                else ("date", str(date.fromisoformat(value[:10])))
            )
        if value.get("dateTime"):
            return ("time", aware(value["dateTime"]).astimezone(UTC).isoformat())
        return ("date", str(date.fromisoformat(value["date"])))

    return dict(
        title=event.get("summary", event.get("title")),
        description=(legacy_plain if legacy else description_text)(
            event.get("description")
        ),
        start=boundary(event["start"]),
        end=boundary(event["end"]),
        visibility=event.get("visibility") or "default",
        transparency=event.get("transparency") or "opaque",
    )


def completion_tracked(session):
    """Planned runs and lifts are tracked unless marked track_completion=false."""
    flag = session.get("track_completion")
    if isinstance(flag, bool):
        return flag
    return session.get("kind") in TRACKED_KINDS


def keep_opt_outs(sessions, approval):
    """Carry an explicit opt-out into a republish that leaves track_completion unset.

    Mutates the manifest sessions in place and returns the session IDs it kept
    untracked, so the publisher sees them instead of a silent change. Only an
    explicit false counts: legacy days stored without the flag were untracked by
    default, not by choice, so they follow the new default.
    """
    prior = {
        d.get("session_id"): d
        for d in ((approval or {}).get("plan") or {}).get("days", [])
        if isinstance(d, dict) and isinstance(d.get("session_id"), str)
    }
    kept = []
    for s in sessions:
        if (
            not isinstance(s, dict)
            or "track_completion" in s
            or not isinstance(s.get("session_id"), str)
        ):
            continue
        before = prior.get(s.get("session_id"))
        if (
            before
            and before.get("track_completion") is False
            and s.get("kind") in TRACKED_KINDS
        ):
            s["track_completion"] = False
            kept.append(s["session_id"])
    return kept


def event_hash(event):
    return digest(canonical_event(event))


def saved_hash_matches(event, saved):
    """Does a live event still match a hash saved by this or a legacy version?"""
    if not saved:
        return False
    return saved in (event_hash(event), digest(canonical_event(event, legacy=True)))


def validate_manifest(value, athlete):
    v = copy.deepcopy(value)
    try:
        if v["version"] != 1 or v["athlete_id"] != athlete:
            raise PublicationError("athlete_scope_mismatch")
        if not v["program_id"] or type(v["revision"]) is not int or v["revision"] < 1:
            raise PublicationError("invalid_program_revision")
        start, end = (
            date.fromisoformat(v["target_start"]),
            date.fromisoformat(v["target_end"]),
        )
        if not start <= end <= start + timedelta(days=90):
            raise PublicationError("invalid_program_dates")
        if (
            not isinstance(v["approval_source"], str)
            or not v["approval_source"].strip()
        ):
            raise PublicationError("training_approval_required")
        if set(v["source_macrocycle"]) != {"plan_id", "revision", "block_id"}:
            raise PublicationError("invalid_macrocycle_reference")
        if not isinstance(v["sessions"], list) or not 1 <= len(v["sessions"]) <= 100:
            raise PublicationError("invalid_sessions")
        identities, bindings = set(), set()
        for s in v["sessions"]:
            identity = s["session_id"]
            ZoneInfo(s["zone"])
            if not identity or identity in identities or s["kind"] not in KINDS:
                raise PublicationError("invalid_session_identity")
            identities.add(identity)
            if "track_completion" in s and type(s["track_completion"]) is not bool:
                raise PublicationError("invalid_completion_tracking")
            if s.get("track_completion") and s["kind"] not in TRACKED_KINDS:
                raise PublicationError("invalid_completion_tracking")
            # Stored explicitly so later readers never re-derive it.
            s["track_completion"] = completion_tracked(s)
            e = canonical_event(s["event"])
            raw = s["event"]
            if (
                not e["title"]
                or not legacy_plain(raw.get("description"))
                or e["start"][0] != e["end"][0]
                or e["end"][1] <= e["start"][1]
            ):
                raise PublicationError("invalid_calendar_event")
            if not s.get("adopt_existing") and description_is_html(raw["description"]):
                raise PublicationError("calendar_description_html")
            if e["start"][0] == "time":
                first = (
                    aware(raw["start"]["dateTime"])
                    .astimezone(ZoneInfo(s["zone"]))
                    .date()
                )
                last = (
                    aware(raw["end"]["dateTime"]).astimezone(ZoneInfo(s["zone"])).date()
                )
                if (
                    raw["start"].get("timeZone") != s["zone"]
                    or raw["end"].get("timeZone") != s["zone"]
                ):
                    raise PublicationError("calendar_timezone_mismatch")
            else:
                first, last = (
                    date.fromisoformat(e["start"][1]),
                    date.fromisoformat(e["end"][1]) - timedelta(days=1),
                )
            if not start <= first <= last <= end:
                raise PublicationError("session_outside_program")
            s["date"] = str(first)
            s.setdefault("calendar_id", "primary")
            if s.get("event_id"):
                binding = (s["calendar_id"], s["event_id"])
                if binding in bindings:
                    raise PublicationError("duplicate_calendar_binding")
                bindings.add(binding)
            if s.get("adopt_existing") and not s.get("event_id"):
                raise PublicationError("adoption_requires_event_id")
        return v
    except (KeyError, TypeError, AttributeError) as exc:
        raise PublicationError("invalid_publication_manifest") from exc


def current_approval(state):
    return state.get("approved_coaching_weeks", {}).get(
        state.get("current_approved_coaching_week")
    )


def macro_reference(state):
    m = state.get("athlete_goals_v1", {}).get("macrocycle_plan", {})
    return dict(
        plan_id=m.get("plan_id"),
        revision=m.get("revision"),
        block_id=m.get("current_block_id"),
    )


def check_basis(state, manifest):
    if macro_reference(state) != manifest["source_macrocycle"]:
        raise PublicationError("macrocycle_changed")
    if (current_approval(state) or {}).get("approval_id") != manifest[
        "source_approval_id"
    ]:
        raise PublicationError("approval_changed")


def snapshot_rows(snapshot, now):
    captured = aware(snapshot["captured_at"])
    if not now - SNAPSHOT_MAX_AGE <= captured <= now + timedelta(seconds=30):
        raise PublicationError("stale_calendar_snapshot")
    rows = snapshot["events"]
    if not isinstance(rows, list):
        raise PublicationError("invalid_calendar_snapshot")
    ids = [(r.get("calendar_id", "primary"), r["id"]) for r in rows]
    if len(ids) != len(set(ids)):
        raise PublicationError("duplicate_snapshot_event")
    return {(r.get("calendar_id", "primary"), r["id"]): r for r in rows}


def connector_request(session, update=False):
    e = session["event"]
    args = dict(
        calendar_id=session["calendar_id"],
        title=e["summary"],
        description=e["description"],
        visibility=e.get("visibility", "private"),
        transparency=e.get("transparency", "opaque"),
        add_google_meet=False,
    )
    if "date" in e["start"]:
        args.update(start_date=e["start"]["date"], end_date=e["end"]["date"])
    else:
        args.update(
            start_time=e["start"]["dateTime"],
            end_time=e["end"]["dateTime"],
            timezone_str=session["zone"],
        )
    if "reminders" in e:
        args["reminders"] = e["reminders"]
    if update:
        args["event_id"] = session["event_id"]
    else:
        args.update(attendees=[], self_attendance="omit")
    return args


def binding_context(state):
    """(pending receipts, active program days by session_id): what binds a session to an event."""
    active = current_approval(state) or {}
    prior = {
        s["session_id"]: s
        for s in active.get("plan", {}).get("days", [])
        if s.get("session_id")
    }
    pending = state.get(KEY, {}).get("pending")
    return (pending or {}).get("receipts", {}), prior


def bound_event_id(session, receipts, prior):
    """The event a step compares for this session: the claim's, the manifest's, or the active program's.

    verify() and finalize() use the first two; preview(), claim() and check add the third.
    """
    sid = session["session_id"]
    return (
        receipts.get(sid, {}).get("event_id")
        or session.get("event_id")
        or prior.get(sid, {}).get("event_id")
    )


def preview(state, manifest, snapshot, now):
    rows = snapshot_rows(snapshot, now)
    receipts, prior = binding_context(state)
    result = []
    for s in manifest["sessions"]:
        sid = s["session_id"]
        previous = prior.get(sid, {})
        bound = bound_event_id(s, receipts, prior)
        row = rows.get((s["calendar_id"], bound)) if bound else None
        record = dict(session_id=sid, title=s["event"]["summary"], event_id=bound)
        if bound:
            if not row or row.get("status") == "cancelled":
                action = "missing"
            elif event_hash(row) == event_hash(s["event"]):
                action = "verify"
            elif receipts.get(sid, {}).get("state") in ("claimed", "verified"):
                action = "conflict"  # Never blindly repeat a possibly accepted write.
            elif saved_hash_matches(
                row,
                s.get("expected_event_hash", previous.get("verified_event_hash")),
            ):
                # Completed/past sessions are history, not a target to rewrite.
                starts = canonical_event(row)["start"]
                past = (
                    aware(starts[1]) < now
                    if starts[0] == "time"
                    else date.fromisoformat(starts[1])
                    < now.astimezone(ZoneInfo(s["zone"])).date()
                )
                action = "past_session_conflict" if past else "update"
            else:
                action = "conflict"
        else:
            action = (
                "reconcile"
                if receipts.get(sid, {}).get("state") == "claimed"
                else "create"
            )
        if action in ("create", "update"):
            desired_start = canonical_event(s["event"])["start"]
            desired_past = (
                aware(desired_start[1]) < now
                if desired_start[0] == "time"
                else date.fromisoformat(desired_start[1])
                < now.astimezone(ZoneInfo(s["zone"])).date()
            )
            if desired_past:
                action = "past_session_conflict"
        record["action"] = action
        if action in ("create", "update"):
            target = {**s, "event_id": bound}
            record["request"] = connector_request(target, action == "update")
        result.append(record)
    return result


def stage(state, manifest, now):
    state = copy.deepcopy(state)
    ledger = state.setdefault(KEY, {})
    fingerprint = digest(manifest)
    active = current_approval(state) or {}
    if active.get("publication_fingerprint") == fingerprint:
        return state, "already_published"
    if ledger.get("pending"):
        if ledger["pending"]["fingerprint"] != fingerprint:
            raise PublicationError("another_publication_pending")
        check_basis(state, manifest)
        return state, "resumed"
    check_basis(state, manifest)
    future_ids = set()
    for s in active.get("plan", {}).get("days", []):
        if not s.get("session_id"):
            continue
        end = canonical_event(s["event"])["end"]
        future = (
            aware(end[1]) > now
            if end[0] == "time"
            else date.fromisoformat(end[1]) > now.astimezone(ZoneInfo(s["zone"])).date()
        )
        if future:
            future_ids.add(s["session_id"])
    if not future_ids <= {s["session_id"] for s in manifest["sessions"]}:
        raise PublicationError("session_removal_requires_explicit_reconciliation")
    if active.get("program_id") == manifest["program_id"]:
        if manifest["revision"] != active.get("revision", 0) + 1:
            raise PublicationError("invalid_program_revision")
        old = {s["session_id"] for s in active["plan"]["days"]}
        if not old <= {s["session_id"] for s in manifest["sessions"]}:
            raise PublicationError("session_removal_requires_explicit_reconciliation")
        for s in manifest["sessions"]:
            prev = next(
                (
                    p
                    for p in active["plan"]["days"]
                    if p["session_id"] == s["session_id"]
                ),
                None,
            )
            if prev and s.get("event_id") != prev.get("event_id"):
                raise PublicationError("calendar_binding_changed")
    ledger["pending"] = dict(
        fingerprint=fingerprint,
        manifest=manifest,
        status="staged",
        staged_at=now.isoformat(),
        receipts={},
    )
    return state, "staged"


def claim(state, session_id, snapshot, now):
    state = copy.deepcopy(state)
    p = state.get(KEY, {}).get("pending")
    if not p:
        raise PublicationError("no_pending_publication")
    check_basis(state, p["manifest"])
    action = next(
        (
            a
            for a in preview(state, p["manifest"], snapshot, now)
            if a["session_id"] == session_id
        ),
        None,
    )
    if not action or action["action"] not in ("create", "update"):
        raise PublicationError("calendar_reconciliation_required")
    p["receipts"][session_id] = dict(
        state="claimed", event_id=action["event_id"], claimed_at=now.isoformat()
    )
    p["status"] = "publishing"
    return state, action


def verify(state, snapshot, now):
    state = copy.deepcopy(state)
    p = state.get(KEY, {}).get("pending")
    if not p:
        raise PublicationError("no_pending_publication")
    check_basis(state, p["manifest"])
    rows = snapshot_rows(snapshot, now)
    bound_ids = {
        (s["calendar_id"], s["event_id"])
        for s in p["manifest"]["sessions"]
        if s.get("event_id")
    }
    problems = []
    for s in p["manifest"]["sessions"]:
        sid = s["session_id"]
        receipt = p["receipts"].get(sid, {})
        eid = receipt.get("event_id") or s.get("event_id")
        candidates = [rows.get((s["calendar_id"], eid))] if eid else []
        if not eid and receipt.get("state") == "claimed":
            candidates = [
                r
                for k, r in rows.items()
                if k[0] == s["calendar_id"]
                and k not in bound_ids
                and r.get("status") != "cancelled"
                and event_hash(r) == event_hash(s["event"])
            ]
        if (
            len(candidates) != 1
            or not candidates[0]
            or candidates[0].get("status") != "confirmed"
            or event_hash(candidates[0]) != event_hash(s["event"])
        ):
            problems.append(sid)
            continue
        row = candidates[0]
        bound_ids.add((s["calendar_id"], row["id"]))
        p["receipts"][sid] = dict(
            state="verified",
            event_id=row["id"],
            calendar_id=s["calendar_id"],
            verified_at=now.isoformat(),
            event_hash=event_hash(row),
            url=row.get("htmlLink", row.get("url")),
        )
    p["status"] = "partial" if problems else "verified"
    return state, problems


def finalize(state, snapshot, now):
    if not state.get(KEY, {}).get("pending"):
        active = current_approval(state)
        if (
            active
            and active.get("publication_fingerprint")
            and all(
                a["action"] == "verify"
                for a in preview(
                    state, {"sessions": active["plan"]["days"]}, snapshot, now
                )
            )
        ):
            return copy.deepcopy(state), copy.deepcopy(active)
        raise PublicationError("no_verified_pending_publication")
    state, problems = verify(state, snapshot, now)
    if problems:
        raise PublicationError("calendar_verification_incomplete")
    p = state[KEY]["pending"]
    m = p["manifest"]
    aid = m["program_id"] + "-" + p["fingerprint"][:12]
    days, schedule = [], []
    for s in m["sessions"]:
        proof = p["receipts"][s["session_id"]]
        days.append(
            {
                **s,
                "event_id": proof["event_id"],
                "verified_event_hash": proof["event_hash"],
            }
        )
        e = s["event"]
        start, end = canonical_event(e)["start"], canonical_event(e)["end"]
        if start[0] == "date":
            day, stop = date.fromisoformat(start[1]), date.fromisoformat(end[1])
            while day < stop:
                schedule.append(
                    dict(
                        date=str(day),
                        zone=s["zone"],
                        title=e["summary"],
                        kind=s["kind"],
                        allDay=True,
                        track_completion=completion_tracked(s),
                        event_id=proof["event_id"],
                    )
                )
                day += timedelta(days=1)
        else:
            first = aware(e["start"]["dateTime"]).astimezone(ZoneInfo(s["zone"]))
            last = aware(e["end"]["dateTime"]).astimezone(ZoneInfo(s["zone"]))
            schedule.append(
                dict(
                    date=str(first.date()),
                    zone=s["zone"],
                    start=first.isoformat().split("T")[1],
                    end=last.isoformat().split("T")[1],
                    title=e["summary"],
                    kind=s["kind"],
                    track_completion=completion_tracked(s),
                    event_id=proof["event_id"],
                )
            )
    approval = dict(
        approval_id=aid,
        approved_at=p["staged_at"],
        approval_source=m["approval_source"],
        status="approved",
        program_id=m["program_id"],
        revision=m["revision"],
        source_macrocycle=m["source_macrocycle"],
        source_approval_id=m["source_approval_id"],
        publication_fingerprint=p["fingerprint"],
        plan=dict(
            title=m["title"],
            target_start=m["target_start"],
            target_end=m["target_end"],
            days=days,
        ),
        implementation_state={
            "publication_receipt": dict(
                approval_id=aid,
                status="published",
                destinations=["calendar"],
                calendar_verified_at=now.isoformat(),
                schedule=schedule,
                sessions=p["receipts"],
            )
        },
    )
    weeks = state.setdefault("approved_coaching_weeks", {})
    key = m["target_start"]
    if key in weeks:
        state.setdefault("approved_program_history_v1", {})[
            weeks[key]["approval_id"]
        ] = weeks[key]
    weeks[key] = approval
    state["current_approved_coaching_week"] = key
    state[KEY]["last_published"] = dict(
        approval_id=aid, fingerprint=p["fingerprint"], published_at=now.isoformat()
    )
    state[KEY]["pending"] = None
    return state, approval


ABANDONED_KEPT = 20


def abandon(state, reason, now):
    """Set aside a staged save that was never committed, keeping a record of it.

    The active program and last_published are untouched. Writes the save already made
    in Calendar or Hevy stay there; the record lists them so a restaged plan can reuse
    them (see program_publication.reusable_from_abandoned) instead of duplicating them.
    """
    state = copy.deepcopy(state)
    ledger = state.setdefault(KEY, {})
    p = ledger.get("pending")
    if not p:
        raise PublicationError("no_pending_publication")
    if not isinstance(reason, str) or not reason.strip():
        raise PublicationError("abandon_reason_required")
    active = current_approval(state) or {}
    committed = {
        active.get("publication_fingerprint"),
        (ledger.get("last_published") or {}).get("fingerprint"),
    }
    if p["fingerprint"] in committed:
        raise PublicationError("pending_publication_already_committed")
    m = p["manifest"]
    calendar = [
        dict(
            session_id=sid,
            state=r.get("state"),
            calendar_id=r.get("calendar_id"),
            event_id=r.get("event_id"),
            event_hash=r.get("event_hash"),
        )
        for sid, r in (p.get("receipts") or {}).items()
    ]
    hevy = [
        dict(
            session_id=sid,
            action=r.get("action"),
            state=r.get("state"),
            routine_id=r.get("routine_id"),
            intent_at=r.get("intent_at"),
        )
        for sid, r in ((p.get("hevy") or {}).get("routines") or {}).items()
        if r.get("action") != "carry"
    ]
    folder = (p.get("hevy") or {}).get("folder") or {}
    hevy_folder = (
        dict(folder_id=folder.get("folder_id"), title=folder.get("title"))
        if folder.get("state") == "ready"
        else None
    )
    record = dict(
        abandoned_at=now.isoformat(),
        reason=reason.strip(),
        fingerprint=p["fingerprint"],
        program_id=m["program_id"],
        revision=m["revision"],
        status=p.get("status"),
        staged_at=p.get("staged_at"),
        active_approval_id=active.get("approval_id"),
        written=dict(calendar=calendar, hevy=hevy, hevy_folder=hevy_folder),
        pending=p,
    )
    kept = ledger.get("abandoned") or []
    ledger["abandoned"] = (kept + [record])[-ABANDONED_KEPT:]
    ledger["pending"] = None
    return state, {k: v for k, v in record.items() if k != "pending"}


def search_window(session):
    """The span to list in a calendar to find a created event whose ID was never recorded.

    verify() matches any unbound event in the session's calendar with the planned content,
    so a readback of the planned start-to-end span includes it. All-day events use the
    local midnights of the session's zone.
    """
    e = canonical_event(session["event"])
    if e["start"][0] == "time":
        return e["start"][1], e["end"][1]
    zone = ZoneInfo(session["zone"])
    return tuple(
        datetime.combine(date.fromisoformat(e[k][1]), time(), zone).isoformat()
        for k in ("start", "end")
    )


def calendar_reads(state, sessions):
    """Which Calendar events a snapshot needs for these manifest sessions.

    Uses the same binding as preview(), claim(), verify() and finalize(): a bound session
    needs its event by (calendar_id, event_id); a create with no event yet needs its
    calendar listed over its time window, so the created event can be found and bound.
    """
    receipts, prior = binding_context(state)
    reads = []
    for s in sessions:
        sid = s["session_id"]
        entry = dict(
            session_id=sid,
            calendar_id=s.get("calendar_id", "primary"),
            title=s["event"].get("summary"),
            state=receipts.get(sid, {}).get("state"),
        )
        bound = bound_event_id(s, receipts, prior)
        if bound:
            entry["event_id"] = bound
        else:
            time_min, time_max = search_window(s)
            entry["search"] = dict(time_min=time_min, time_max=time_max)
        reads.append(entry)
    return reads


def managed_days(state):
    """The active program's days that have a session and a Calendar event to compare."""
    return [
        d
        for d in ((current_approval(state) or {}).get("plan") or {}).get("days", [])
        if isinstance(d, dict) and d.get("session_id") and d.get("event")
    ]


def next_step(state):
    """The next publish_training.py command for the pending save, or the active program."""
    p = state.get(KEY, {}).get("pending")
    if not p:
        if managed_days(state):
            return dict(
                command="check --snapshot SNAPSHOT",
                why="Nothing is pending. check confirms Calendar still matches the "
                "active program; a change starts with validate --plan PLAN.",
            )
        return dict(
            command="validate --plan PLAN",
            why="Nothing is pending and there is no active program to check.",
        )
    hevy = (pending_summary(state) or {}).get("hevy")
    if hevy and hevy["verified"] < hevy["routines_to_write"]:
        return dict(
            command="hevy",
            why="Hevy routines are not all written and read back; commit refuses "
            "until they are.",
        )
    states = {
        s["session_id"]: p["receipts"].get(s["session_id"], {}).get("state")
        for s in p["manifest"]["sessions"]
    }
    if all(v == "verified" for v in states.values()):
        return dict(
            command="commit --snapshot SNAPSHOT",
            why="Every session is verified; commit rechecks them and activates.",
        )
    claimed = sorted(sid for sid, v in states.items() if v == "claimed")
    if not claimed:
        source = (
            "--plan PLAN"
            if p["manifest"].get("publication_plan")
            else "--file MANIFEST"
        )
        return dict(
            command=f"preview {source} --snapshot SNAPSHOT",
            why="Shows each unverified session's action. Claim each create or update "
            "(--output ACTION claim --session-id ID --snapshot SNAPSHOT) and send its "
            "request, resolve any conflict or missing event, then verify.",
        )
    return dict(
        command="verify --snapshot SNAPSHOT",
        why="Read back the events written for "
        + ", ".join(claimed)
        + ". If one isn't found, don't write it again: search its window and "
        "bind a unique match.",
    )


def publication_status(state):
    """What status prints: the active program, the pending save, the reads and the next step."""
    p = state.get(KEY, {}).get("pending")
    active = current_approval(state) or {}
    sessions = p["manifest"]["sessions"] if p else managed_days(state)
    return dict(
        active_approval_id=active.get("approval_id"),
        pending=pending_summary(state),
        calendar_reads=dict(
            source="pending" if p else "active" if sessions else None,
            max_age_seconds=int(SNAPSHOT_MAX_AGE.total_seconds()),
            sessions=calendar_reads(state, sessions),
        ),
        next=next_step(state),
    )


def pending_summary(state):
    p = state.get(KEY, {}).get("pending")
    if not p:
        return None
    result = dict(
        status=p["status"],
        program_id=p["manifest"]["program_id"],
        revision=p["manifest"]["revision"],
        session_count=len(p["manifest"]["sessions"]),
        verified_count=sum(r["state"] == "verified" for r in p["receipts"].values()),
        staged_at=p["staged_at"],
    )
    extra = p["manifest"].get("publication_plan")
    if (
        extra
    ):  # Staged from a plan file: Hevy routines are part of the same publication.
        writes = [
            sid
            for sid, r in extra["hevy"]["routines"].items()
            if r["action"] == "write"
        ]
        ledger = (p.get("hevy") or {}).get("routines") or {}
        result["hevy"] = dict(
            routines_to_write=len(writes),
            verified=sum(
                (ledger.get(sid) or {}).get("state") == "verified" for sid in writes
            ),
        )
        result["watch_runs"] = len(
            (extra["watch"]["document"] or {}).get("workouts", [])
        )
    return result


class PublicationStore:
    def __init__(self, db, athlete):
        self.db, self.athlete = db, athlete

    def read(self):
        return StateStore(self.db, self.athlete, PublicationError).state()

    def mutate(self, operation):
        with StateStore(self.db, self.athlete, PublicationError).locked() as tx:
            before = tx.state
            state, result = operation(before)
            owned = {
                KEY,
                "approved_coaching_weeks",
                "current_approved_coaching_week",
                "approved_program_history_v1",
            }
            before_other = {k: v for k, v in before.items() if k not in owned}
            after_other = {k: v for k, v in state.items() if k not in owned}
            if before_other != after_other:
                raise PublicationError("unrelated_state_changed")
            tx.replace(state)
            return result
