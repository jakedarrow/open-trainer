"""Evidence-gated return-to-training phases for recorded concerns.

Phases: protect -> reintroduce -> rebuild -> cleared. Time sets a minimum;
progress needs evidence: sessions that actually loaded the concern (matched
through the exercise library) with the athlete's pain reports within the record's
limit and no next-morning worsening. Silence never advances a phase. A flare
can move a concern back any number of phases. The athlete can clear a concern
explicitly (their words as approval_source) once at least one loaded session
was tolerated.

State lives at bot_state.injury_phases_v1 keyed by concern_id. This tracker is
the only place that decides which concerns are active: `active_concerns` (every
record not cleared). Readers get it through `state_store.active_concerns`.
injury_signal rows are evidence: a record cites them in `signal_ids`, and rows no
record covers are proposals to track (`untracked_signals`), never active
concerns. They are never rewritten (ingestion re-upserts them as active).
Phases feed exercise selection: protect excludes matching movements,
reintroduce and rebuild attach cautions, cleared adds nothing.
"""

import copy
from datetime import date

from trainer import exercise_library
from trainer.exercise_selection import MATCH_KEYS, constraint_hits
from trainer.trainer_core import kind
from trainer.training_strategy import digest
from trainer import state_store
from trainer.state_store import StateStore

KEY = "injury_phases_v1"
PHASES = ("protect", "reintroduce", "rebuild", "cleared")
MIN_DAYS = {"protect": 7, "reintroduce": 7, "rebuild": 14}
# Loaded, tolerated sessions needed to leave each phase (protect needs a
# tolerated daily-life/rest report instead, since loading is excluded there).
REQUIRED_SESSIONS = {"protect": 0, "reintroduce": 2, "rebuild": 3}
DEFAULT_PAIN_LIMIT = 3
ACTIONS = ("start", "advance", "regress", "clear_attested")
PHASE_EFFECT = {
    "protect": ("exclude", "Protect phase: keep load off this area."),
    "reintroduce": (
        "caution",
        "Reintroduce phase: reduced load, at least 3 reps in reserve, stop if pain exceeds the limit.",
    ),
    "rebuild": (
        "caution",
        "Rebuild phase: normal loading; report pain during and the next morning.",
    ),
}


class InjuryPhaseError(ValueError):
    pass


def records(state):
    return copy.deepcopy((state.get(KEY) or {}).get("records", {}))


def active_concerns(book):
    """The active concerns: every tracked record not cleared, oldest concern_id first.

    `book` is the bot_state.injury_phases_v1 value. Rows keep the record fields and
    add `id`, `canonical_region` and `status: "active"` so callers that used to
    read injury_signal rows read these unchanged.
    """
    return [
        {**r, "id": cid, "canonical_region": r["region"], "status": "active"}
        for cid, r in sorted(records({KEY: book}).items())
        if r["phase"] != "cleared"
    ]


def untracked_signals(book, rows):
    """injury_signal rows no record cites: proposals to track, not active concerns."""
    covered = {sid for r in records({KEY: book}).values() for sid in r["signal_ids"]}
    return [r for r in rows if r["id"] not in covered]


def phase_constraints(state):
    """Active phases as exercise-selection constraints (same shape as environment constraints)."""
    result = []
    for cid, r in sorted(records(state).items()):
        if r["phase"] in PHASE_EFFECT:
            action, text = PHASE_EFFECT[r["phase"]]
            result.append(
                {
                    "id": f"injury_phase:{cid}",
                    "action": action,
                    "match": r["loads"],
                    "reason": f"{r['label']}: {text}",
                    "source": "injury_phases_v1",
                }
            )
    return result


def session_loads(record, titles, library, index):
    """Library entries in a session that load the concern."""
    keys = {exercise_library.resolve(t, index=index) for t in titles} - {None}
    rule = {"id": "x", "match": record["loads"]}
    return sorted(k for k in keys if constraint_hits(k, library[k], [rule]))


# Runs come from Apple Health with no exercise list. A run counts as loading a
# concern when any running entry in the library loads it, and can be cited
# as phase evidence as workout:apple_health:<id>.
RUN_ENTRY_PREFIX = "ex_running_"
HEVY_REF = "workout:hevy:"
OPENTRAINER_REF = "workout:opentrainer:"
LIFT_REFS = (OPENTRAINER_REF, HEVY_REF)
RUN_REF = "workout:apple_health:"


def run_loads(record, library):
    """Running library entries that load the concern."""
    rule = {"id": "x", "match": record["loads"]}
    return sorted(
        k
        for k, e in library.items()
        if k.startswith(RUN_ENTRY_PREFIX) and constraint_hits(k, e, [rule])
    )


def workout_loads(record, workout_kind, titles, library, index=None):
    """Library entries in a run or lift that load the concern (empty: not loaded)."""
    if workout_kind == "run":
        return run_loads(record, library)
    index = index if index is not None else exercise_library.name_index(library)
    return session_loads(record, titles or (), library, index)


def checkin_evidence(record, review_state):
    """Check-ins that asked about this concern since its phase started, as refs
    the tracker can cite. Pain numbers stay in the athlete's words (`responses`); nothing
    here advances or clears a phase."""
    result = []
    for sid, s in sorted((review_state or {}).get("sessions", {}).items()):
        asked = next(
            (
                t
                for t in s.get("tracked_concerns") or ()
                if t["concern_id"] == record["concern_id"]
            ),
            None,
        )
        if not asked or s.get("local_day", "") < record["phase_since"]:
            continue
        aliases = sorted(
            s.get("aliases", []),
            key=lambda a: (
                0 if a.startswith("opentrainer:") else 1 if a.startswith("hevy:") else 2
            ),
        )
        ref = "workout:" + aliases[0] if aliases else None
        result.append(
            {
                "workout_ref": ref,
                # verify accepts OpenTrainer/Hevy lifts and Apple Health runs.
                "citable": bool(
                    ref
                    and (
                        ref.startswith(LIFT_REFS)
                        or (ref.startswith(RUN_REF) and s.get("kind") == "run")
                    )
                ),
                "feedback_ref": "feedback:" + sid,
                "date": s.get("local_day"),
                "kind": s.get("kind"),
                "phase_when_asked": asked["phase"],
                "loaded_exercises": asked["loaded_exercises"],
                "responses": [
                    {"phase": f.get("phase"), "text": f.get("text")}
                    for f in s.get("feedback", [])
                    if record["concern_id"] in f.get("concern_ids", ())
                ],
            }
        )
    return result


def eligibility(record, today, loaded_sessions):
    """What the next forward step still needs. loaded_sessions: refs since phase start."""
    phase = record["phase"]
    if phase == "cleared":
        return {"next_phase": None}
    days = (today - date.fromisoformat(record["phase_since"])).days
    need_days = MIN_DAYS[phase]
    need_sessions = REQUIRED_SESSIONS[phase]
    return {
        "next_phase": PHASES[PHASES.index(phase) + 1],
        "days_in_phase": days,
        "min_days": need_days,
        "loaded_sessions_since_phase_start": loaded_sessions,
        "sessions_required": need_sessions,
        "time_met": days >= need_days,
        "sessions_available": len(loaded_sessions) >= need_sessions,
        "note": "Each session also needs the athlete's pain report within the limit and no next-morning worsening.",
    }


def _text(request, key):
    if not isinstance(request.get(key), str) or not request[key].strip():
        raise InjuryPhaseError(f"{key}_required")


def validate(request, athlete, library=None):
    if (
        not isinstance(request, dict)
        or request.get("version") != 1
        or request.get("athlete_id") != athlete
    ):
        raise InjuryPhaseError("invalid_injury_phase_request")
    if request.get("action") not in ACTIONS:
        raise InjuryPhaseError("invalid_action")
    for key in ("concern_id", "approval_source", "reason"):
        _text(request, key)
    if "expected_hash" not in request:
        raise InjuryPhaseError("expected_hash_required")
    library = library if library is not None else exercise_library.load()
    if request["action"] == "start":
        start = request.get("start")
        if not isinstance(start, dict):
            raise InjuryPhaseError("start_details_required")
        for key in ("label", "region", "side"):
            if not isinstance(start.get(key), str) or not start[key].strip():
                raise InjuryPhaseError(f"start_{key}_required")
        if not isinstance(start.get("signal_ids"), list) or not start["signal_ids"]:
            raise InjuryPhaseError("signal_ids_required")
        loads = start.get("loads")
        if (
            not isinstance(loads, dict)
            or not loads
            or set(loads) - set(MATCH_KEYS)
            or any(not isinstance(v, list) or not v for v in loads.values())
        ):
            raise InjuryPhaseError("loads_match_required")
        missing = [x for x in loads.get("exercise_ids", []) if x not in library]
        if missing:
            raise InjuryPhaseError("unknown_load_exercise:" + ",".join(missing))
        if start.get("phase", "protect") not in PHASES[:3]:
            raise InjuryPhaseError("invalid_start_phase")
        limit = start.get("pain_limit", DEFAULT_PAIN_LIMIT)
        if type(limit) is not int or not 0 <= limit <= 5:
            raise InjuryPhaseError("invalid_pain_limit")
    if request["action"] in ("advance", "clear_attested"):
        sessions = request.get("sessions", [])
        if not isinstance(sessions, list):
            raise InjuryPhaseError("invalid_sessions")
        for s in sessions:
            if (
                not isinstance(s, dict)
                or not str(s.get("workout_ref", "")).startswith("workout:")
                or not str(s.get("feedback_ref", "")).startswith("feedback:")
                or type(s.get("pain_0_10")) not in (int, float)
                or not 0 <= s["pain_0_10"] <= 10
                or type(s.get("next_morning_worse")) is not bool
            ):
                raise InjuryPhaseError("session_evidence_incomplete")
        reports = request.get("pain_reports", [])
        if not isinstance(reports, list) or any(
            not isinstance(r, dict)
            or not str(r.get("feedback_ref", "")).startswith("feedback:")
            or type(r.get("pain_0_10")) not in (int, float)
            for r in reports
        ):
            raise InjuryPhaseError("invalid_pain_reports")
    if request["action"] == "regress" and request.get("to_phase") not in PHASES[:3]:
        raise InjuryPhaseError("invalid_regress_phase")
    return copy.deepcopy(request)


def transition(state, request, now, verified):
    """Pure transition. `verified` holds `workouts` (workout_ref -> {date, loads:
    [exercise_ids]}), `feedback_refs`, and `checkins` (feedback_ref -> {workout_refs,
    answered: [concern_ids]}); the store fills it from PostgreSQL before calling."""
    today = now.date()
    book = copy.deepcopy(state.get(KEY) or {"records": {}, "history": []})
    cid = request["concern_id"]
    old = book["records"].get(cid)
    if old and old.get("last_request_hash") == digest(request):
        return copy.deepcopy(state), {
            "status": "already_applied",
            "phase": old["phase"],
        }
    if (digest(old) if old else None) != request["expected_hash"]:
        raise InjuryPhaseError("concern_changed")
    action = request["action"]
    evidence = []
    if action == "start":
        if old:
            raise InjuryPhaseError("concern_already_tracked")
        s = request["start"]
        record = {
            "concern_id": cid,
            "label": s["label"],
            "region": s["region"],
            "side": s["side"],
            "signal_ids": list(s["signal_ids"]),
            "loads": s["loads"],
            "pain_limit": s.get("pain_limit", DEFAULT_PAIN_LIMIT),
            "phase": s.get("phase", "protect"),
            "phase_since": today.isoformat(),
            "started_on": today.isoformat(),
        }
        new_phase = record["phase"]
    else:
        if not old:
            raise InjuryPhaseError("concern_not_tracked")
        record = copy.deepcopy(old)
        if old["phase"] == "cleared" and action != "regress":
            raise InjuryPhaseError("concern_already_cleared")
        if action == "regress":
            new_phase = request["to_phase"]
            if old["phase"] != "cleared" and PHASES.index(new_phase) >= PHASES.index(
                old["phase"]
            ):
                raise InjuryPhaseError("regress_must_move_back")
        else:
            evidence = _check_evidence(record, request, verified)
            if action == "advance":
                new_phase = PHASES[PHASES.index(old["phase"]) + 1]
                days = (today - date.fromisoformat(old["phase_since"])).days
                if days < MIN_DAYS[old["phase"]]:
                    raise InjuryPhaseError(
                        f"min_days_not_met:{days}/{MIN_DAYS[old['phase']]}"
                    )
                if old["phase"] == "protect":
                    ok = [
                        r
                        for r in request.get("pain_reports", [])
                        if r["feedback_ref"] in verified["feedback_refs"]
                        and r["pain_0_10"] <= record["pain_limit"]
                    ]
                    if not ok:
                        raise InjuryPhaseError("tolerated_pain_report_required")
                    evidence = ok
                elif len(evidence) < REQUIRED_SESSIONS[old["phase"]]:
                    raise InjuryPhaseError(
                        f"tolerated_sessions_required:{len(evidence)}/{REQUIRED_SESSIONS[old['phase']]}"
                    )
            else:  # clear_attested
                new_phase = "cleared"
                if not evidence:
                    raise InjuryPhaseError("tolerated_loaded_session_required")
        record["phase"], record["phase_since"] = new_phase, today.isoformat()
    record["last_request_hash"] = digest(request)
    entry = {
        "concern_id": cid,
        "action": action,
        "from": (old or {}).get("phase"),
        "to": new_phase,
        "at": now.isoformat(),
        "approval_source": request["approval_source"],
        "reason": request["reason"],
        "evidence": evidence,
    }
    if new_phase == "cleared":
        record["cleared_on"] = today.isoformat()
        record["clearance_basis"] = (
            "user_attested" if action == "clear_attested" else "phase_criteria"
        )
    elif "cleared_on" in record:
        record.pop("cleared_on")
        record.pop("clearance_basis", None)
    book["records"][cid] = record
    book["history"].append(entry)
    updated = copy.deepcopy(state)
    updated[KEY] = book
    return updated, {
        "status": "recorded",
        "concern_id": cid,
        "phase": new_phase,
        "hash": digest(record),
    }


def _check_evidence(record, request, verified):
    """Sessions cited in the request that PostgreSQL confirms loaded this concern after
    the phase started and were tolerated within the limit.

    Every session's pain report must be its own check-in's answer about this
    concern: the cited feedback is the check-in for
    that workout (one of its aliases), and the athlete answered it about this concern."""
    good, seen, checkins = [], set(), set()
    since = record["phase_since"]
    for s in request.get("sessions", []):
        ref = s["workout_ref"]
        fact = verified["workouts"].get(ref)
        if ref in seen:
            raise InjuryPhaseError("duplicate_session_evidence")
        seen.add(ref)
        if not fact:
            raise InjuryPhaseError("unknown_workout:" + ref)
        if s["feedback_ref"] not in verified["feedback_refs"]:
            raise InjuryPhaseError("unknown_feedback:" + s["feedback_ref"])
        checkin = verified.get("checkins", {}).get(s["feedback_ref"]) or {}
        if ref not in checkin.get("workout_refs", ()):
            raise InjuryPhaseError("feedback_not_for_session:" + ref)
        if record["concern_id"] not in checkin.get("answered", ()):
            raise InjuryPhaseError("no_checkin_answer_for_concern:" + ref)
        # Workouts sharing a check-in (duplicate Apple Health rows for one run, or
        # overlapping workouts merged into one check-in) have one pain report: one session.
        if s["feedback_ref"] in checkins:
            raise InjuryPhaseError("duplicate_session_evidence")
        checkins.add(s["feedback_ref"])
        if fact["date"] < since and request["action"] == "advance":
            raise InjuryPhaseError("session_before_phase_start:" + ref)
        if not fact["loads"]:
            raise InjuryPhaseError("session_did_not_load_concern:" + ref)
        if s["pain_0_10"] > record["pain_limit"] or s["next_morning_worse"]:
            raise InjuryPhaseError("session_not_tolerated:" + ref)
        good.append({**s, "date": fact["date"], "loaded_exercises": fact["loads"]})
    return good


class InjuryPhaseStore:
    """Applies transitions under a row lock after verifying cited evidence in PostgreSQL."""

    def __init__(self, db, athlete, library=None):
        self.db, self.athlete = db, athlete
        self.library = library if library is not None else exercise_library.load()

    def read(self):
        return StateStore(self.db, self.athlete, InjuryPhaseError).state()

    def verify(self, c, state, request):
        record = (state.get(KEY) or {}).get("records", {}).get(
            request["concern_id"]
        ) or {"loads": (request.get("start") or {}).get("loads", {})}
        refs = [s["workout_ref"] for s in request.get("sessions", [])]
        lift_refs = [
            (prefix.split(":")[1], r[len(prefix) :])
            for r in refs
            for prefix in LIFT_REFS
            if r.startswith(prefix)
        ]
        run_ids = [r[len(RUN_REF) :] for r in refs if r.startswith(RUN_REF)]
        c.execute("SELECT home_tz FROM athlete WHERE athlete_id=%s", (self.athlete,))
        zone = c.fetchone()["home_tz"]
        workouts = {}
        if lift_refs:
            lift_sources = sorted({src for src, _ in lift_refs})
            lift_ids = sorted({wid for _, wid in lift_refs})
            c.execute(
                """SELECT w.source, w.external_id, (w.start_time AT TIME ZONE %s)::date AS day, s.exercise_title
                FROM workout w JOIN lift_set s ON s.athlete_id=w.athlete_id AND s.source=w.source
                  AND s.workout_external_id=w.external_id
                WHERE w.athlete_id=%s AND w.source=ANY(%s) AND w.external_id=ANY(%s)""",
                (zone, self.athlete, lift_sources, lift_ids),
            )
            titles = {}
            for row in c.fetchall():
                key = (row.get("source", "hevy"), row["external_id"])
                entry = titles.setdefault(
                    key, {"date": str(row["day"]), "titles": set()}
                )
                entry["titles"].add(row["exercise_title"])
            index = exercise_library.name_index(self.library)
            for (src, wid), entry in titles.items():
                workouts[f"workout:{src}:{wid}"] = {
                    "date": entry["date"],
                    "loads": session_loads(
                        record, entry["titles"], self.library, index
                    ),
                }
        if run_ids:
            c.execute(
                """SELECT external_id, workout_type, (start_time AT TIME ZONE %s)::date AS day
                FROM workout WHERE athlete_id=%s AND source='apple_health' AND external_id=ANY(%s)""",
                (zone, self.athlete, run_ids),
            )
            for row in c.fetchall():
                # Only runs load through the library; other Apple Health workouts
                # have no exercise list, so they load nothing we can see.
                workouts[RUN_REF + row["external_id"]] = {
                    "date": str(row["day"]),
                    "loads": run_loads(record, self.library)
                    if kind(row) == "run"
                    else [],
                }
        sessions = (state.get("post_workout_review_v1") or {}).get("sessions", {})
        return {
            "workouts": workouts,
            "feedback_refs": {"feedback:" + sid for sid in sessions},
            "checkins": {
                "feedback:" + sid: {
                    "workout_refs": ["workout:" + a for a in s.get("aliases", [])],
                    "answered": sorted(
                        {
                            cid
                            for f in s.get("feedback", [])
                            for cid in f.get("concern_ids", ())
                        }
                    ),
                }
                for sid, s in sessions.items()
            },
        }

    def preview(self, request, now):
        with self.db.get_cursor() as c:
            state = state_store.read_state(c, self.athlete, InjuryPhaseError)
            return transition(state, request, now, self.verify(c, state, request))[1]

    def commit(self, request, now):
        with StateStore(self.db, self.athlete, InjuryPhaseError).locked() as tx:
            state, result = transition(
                tx.state, request, now, self.verify(tx.cursor, tx.state, request)
            )
            if result["status"] == "recorded":
                tx.replace(state)
            return result
