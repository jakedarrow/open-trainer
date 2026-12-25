"""The only module that runs SQL against bot_state and the tables copied from it.

bot_state holds one JSON value per athlete (`bot_state.state`). Each top-level key
is owned by one module, which decides its shape. This is the complete list of
top-level keys live code reads or writes (docs/ARCHITECTURE.md explains each):

    key                                  owner (writes it)          other writers / notes
    approved_coaching_weeks,             coaching_publication       program_publication builds the
    current_approved_coaching_week                                  implementation_state it commits
    approved_program_history_v1          coaching_publication
    coaching_publication_v1              coaching_publication       the publication ledger
    athlete_goals_v1                     training_strategy          macrocycle_plan
                                         training_environment       training_environment
                                         (none)                     coaching_preferences, activity_rings,
                                                                    daily_steps, bodyweight_trend,
                                                                    protein_target: set by hand
    training_strategy_v1                 training_strategy          consistency ledger
    macrocycle_history_v1                training_strategy          previous macrocycle revisions
    training_environment_history_v1      training_environment       previous environment revisions
    injury_phases_v1                     injury_phases
    post_workout_review_v1               post_workout_review        discord_checkins (outbox), feedback_routing
                                                                    (plain_feedback), scripts/discord_history,
                                                                    scripts/import_unthreaded_feedback,
                                                                    checkin_replies (`handled` on replies)
    sync_alerts_v1                       sync_alerts
    pi_fallback_v1                       job_heartbeat              Pi/GitHub takeover messages
    bodyweight_v1                        bodyweight
    food_log_reminder_v1                 food_log_reminder          evening #nutrition reminder outbox
    agent_trainer_review_v1              trainer_handoffs           handoff journal

Ways to write, matching what each caller relied on before this module existed:

- `save_key` replaces one top-level key in a single UPDATE. The UPDATE takes the
  row lock and recomputes from the latest committed value, so concurrent saves
  to different keys never overwrite each other.
- `save_merged` is `save_key` for the Discord jobs (check-ins, weigh-ins, food
  reminder), whose keys the phone app also writes. Under the row lock it re-reads
  the key and keeps whatever was committed since the job read it
  (`merge_changes`), so a job's stale copy never erases an app entry.
- `merge_key` shallow-merges into one top-level key (also one UPDATE).
- `locked` reads the whole value under `SELECT ... FOR UPDATE` and lets the
  caller write the whole value back with `replace` in the same transaction.
  Only use it where the caller computes a new whole state from the one it read
  (publication, strategy, training environment, injury phases); the row lock
  makes that safe against every other writer.

`locked(..., create=True)` first creates an empty row for an athlete that has
none, so the phone app can save on a fresh install, where setup creates only
the `athlete` row. Jobs keep the default and still report a missing row.

Cursor-level functions take an open cursor so callers already inside a
transaction keep their transaction boundaries. Reads never fall back to `{}` on
errors; a missing row is either reported with the caller's exception type or,
where the caller tolerated it before, returned as empty.

Tables (migrations/008_bot_state_tables.sql). Three groups of data also live
in their own tables; callers still see the same JSON shapes:

    group      bot_state value                                   tables
    concerns   injury_phases_v1 (records, history)               injury_concern, injury_concern_event
    programs   approved_coaching_weeks,                          approved_program (slot 'week' or
               approved_program_history_v1,                      'history'); the current week is in
               current_approved_coaching_week                    bot_state_table_sync.shape
    sessions   post_workout_review_v1.sessions                   checkin_session

Every write above still updates bot_state first. In the same transaction, so
under the same row lock, it then copies each group the write touched from the new
bot_state value into its tables (in SQL, so numbers and text are copied exactly)
and records the md5 of that value in bot_state_table_sync. A copy that fails is
rolled back to a savepoint and logged; the bot_state write still commits.

Reads use the tables for a group only when its recorded md5 equals the md5 of the
bot_state value read in the same call. Otherwise (migration not applied, data not
copied yet by scripts/backfill_bot_state_tables.py, a failed copy, or a write by
code that predates the tables) they return bot_state's value, as before.
"""

from contextlib import contextmanager
import json
import logging

import psycopg2

MISSING = "athlete_state_missing"
SYNC_TABLE = "bot_state_table_sync"
PROGRAM_KEYS = (
    "approved_coaching_weeks",
    "current_approved_coaching_week",
    "approved_program_history_v1",
)
DOMAIN_KEYS = {
    "concerns": ("injury_phases_v1",),
    "programs": PROGRAM_KEYS,
    "sessions": ("post_workout_review_v1",),
}
DOMAINS = tuple(DOMAIN_KEYS)
log = logging.getLogger(__name__)


# --- what each table group holds, in SQL over a bot_state row `b` --------------

# The exact bot_state value a group's tables are copied from. Absent program keys
# stay absent, so an absent key and a JSON null never hash the same.
_SOURCE = {
    "concerns": "b.state->'injury_phases_v1'",
    "programs": "(SELECT jsonb_object_agg(key, value) FROM jsonb_each(b.state) "
    "WHERE key IN ('approved_coaching_weeks','current_approved_coaching_week',"
    "'approved_program_history_v1'))",
    "sessions": "b.state->'post_workout_review_v1'->'sessions'",
}


def _md5(domain):
    return f"md5(COALESCE(({_SOURCE[domain]})::text, ''))"


def _is(path, kind):
    return f"COALESCE(jsonb_typeof({path})='{kind}', false)"


_WEEKS = "b.state->'approved_coaching_weeks'"
_HISTORY = "b.state->'approved_program_history_v1'"
_RECORDS = "b.state->'injury_phases_v1'->'records'"
_EVENTS = "b.state->'injury_phases_v1'->'history'"
_SESSIONS = _SOURCE["sessions"]

# Which parts of the value are in tables (only objects/arrays are; anything else
# stays in bot_state alone), plus the current week pointer.
_SHAPE = {
    "concerns": f"jsonb_build_object('records', {_is(_RECORDS, 'object')}, "
    f"'history', {_is(_EVENTS, 'array')})",
    "programs": f"jsonb_build_object('weeks', {_is(_WEEKS, 'object')}, "
    f"'history', {_is(_HISTORY, 'object')}) || CASE WHEN "
    "b.state ? 'current_approved_coaching_week' THEN jsonb_build_object('current', "
    "b.state->'current_approved_coaching_week') ELSE '{}'::jsonb END",
    "sessions": f"jsonb_build_object('sessions', {_is(_SESSIONS, 'object')})",
}


def _each(path, kind="object"):
    fn = "jsonb_each" if kind == "object" else "jsonb_array_elements"
    empty = "'{}'::jsonb" if kind == "object" else "'[]'::jsonb"
    return f"{fn}(CASE WHEN {_is(path, kind)} THEN {path} ELSE {empty} END)"


_ROW = "FROM bot_state b, {each} WHERE b.athlete_id=%(a)s"
_COPY = {
    "concerns": [
        "DELETE FROM injury_concern WHERE athlete_id=%(a)s",
        "DELETE FROM injury_concern_event WHERE athlete_id=%(a)s",
        "INSERT INTO injury_concern (athlete_id, concern_id, body) "
        "SELECT b.athlete_id, e.key, e.value "
        + _ROW.format(each=_each(_RECORDS) + " e"),
        "INSERT INTO injury_concern_event (athlete_id, position, body) "
        "SELECT b.athlete_id, e.n - 1, e.value "
        + _ROW.format(each=_each(_EVENTS, "array") + " WITH ORDINALITY e(value, n)"),
    ],
    "programs": [
        "DELETE FROM approved_program WHERE athlete_id=%(a)s",
        "INSERT INTO approved_program (athlete_id, slot, program_key, body) "
        "SELECT b.athlete_id, 'week', e.key, e.value "
        + _ROW.format(each=_each(_WEEKS) + " e"),
        "INSERT INTO approved_program (athlete_id, slot, program_key, body) "
        "SELECT b.athlete_id, 'history', e.key, e.value "
        + _ROW.format(each=_each(_HISTORY) + " e"),
    ],
    "sessions": [
        "DELETE FROM checkin_session WHERE athlete_id=%(a)s",
        "INSERT INTO checkin_session (athlete_id, session_id, body) "
        "SELECT b.athlete_id, e.key, e.value "
        + _ROW.format(each=_each(_SESSIONS) + " e"),
    ],
}

# What the tables hold, rebuilt as JSON. One statement, so one snapshot: the md5
# beside it always describes these rows.
_TABLES = """CASE s.domain
    WHEN 'concerns' THEN jsonb_build_object(
        'records', (SELECT jsonb_object_agg(concern_id, body) FROM injury_concern
                    WHERE athlete_id=s.athlete_id),
        'history', (SELECT jsonb_agg(body ORDER BY position) FROM injury_concern_event
                    WHERE athlete_id=s.athlete_id))
    WHEN 'programs' THEN jsonb_build_object(
        'weeks', (SELECT jsonb_object_agg(program_key, body) FROM approved_program
                  WHERE athlete_id=s.athlete_id AND slot='week'),
        'history', (SELECT jsonb_object_agg(program_key, body) FROM approved_program
                    WHERE athlete_id=s.athlete_id AND slot='history'))
    WHEN 'sessions' THEN jsonb_build_object(
        'sessions', (SELECT jsonb_object_agg(session_id, body) FROM checkin_session
                     WHERE athlete_id=s.athlete_id))
    END"""

_COUNTS = {
    "concerns": {
        "concerns": f"(SELECT count(*) FROM {_each(_RECORDS)})",
        "concern events": f"(SELECT count(*) FROM {_each(_EVENTS, 'array')})",
    },
    "programs": {
        "approved weeks": f"(SELECT count(*) FROM {_each(_WEEKS)})",
        "program history": f"(SELECT count(*) FROM {_each(_HISTORY)})",
    },
    "sessions": {"check-in sessions": f"(SELECT count(*) FROM {_each(_SESSIONS)})"},
}


def _domains(keys):
    if keys is None:
        return list(DOMAINS)
    return [d for d in DOMAINS if set(DOMAIN_KEYS[d]) & set(keys)]


def tables_ready(c):
    """True once migration 008 is applied (its last table exists)."""
    c.execute(f"SELECT to_regclass('{SYNC_TABLE}') IS NOT NULL AS ready")
    row = c.fetchone()
    return bool(row and row.get("ready"))


# --- reads ---------------------------------------------------------------------
#
# Each read keeps the bot_state query it always had and adds, from the same row,
# the md5 of each group it needs and whether migration 008 is applied. Groups
# whose tables were written from exactly that value are then read from the tables.

_READY = f"to_regclass('{SYNC_TABLE}') IS NOT NULL AS tables_ready"


def _select_raw(c, columns, params, athlete, domains, lock=False):
    """One bot_state row with `columns`, md5 hashes for `domains` and `tables_ready`."""
    extra = "".join(f", {_md5(d)} AS {d}_md5" for d in domains)
    c.execute(
        f"SELECT {columns}{extra}, {_READY} FROM bot_state b WHERE athlete_id=%s"
        + (" FOR UPDATE" if lock else ""),
        (*params, athlete),
    )
    return c.fetchone()


def _select(c, columns, params, athlete, domains, lock=False):
    """One bot_state row with `columns`, plus the groups' tables that match it."""
    row = _select_raw(c, columns, params, athlete, domains, lock=lock)
    return row, _matching_tables(c, athlete, row, domains)


def _matching_current_week(c, athlete, row):
    """(current_key, week) from approved_program when the programs group matches."""
    if not (row and row.get("tables_ready")):
        return None
    c.execute(
        f"SELECT s.shape, p.body AS week FROM {SYNC_TABLE} s "
        "LEFT JOIN approved_program p "
        "ON p.athlete_id=s.athlete_id AND p.slot='week' "
        "AND p.program_key=s.shape->>'current' "
        "WHERE s.athlete_id=%s AND s.domain='programs' AND s.source_md5=%s",
        (athlete, row.get("programs_md5")),
    )
    match = c.fetchone()
    if not match:
        return None
    shape = match["shape"] or {}
    current = shape.get("current")
    if not shape.get("weeks") or not isinstance(current, str):
        return None
    return current, match["week"]


def _matching_current_approval_id(c, athlete, row):
    """(matched, approval_id) from approved_program when the programs group matches."""
    if not (row and row.get("tables_ready")):
        return False, None
    c.execute(
        f"SELECT s.shape, p.body->'approval_id' AS approval_id FROM {SYNC_TABLE} s "
        "LEFT JOIN approved_program p "
        "ON p.athlete_id=s.athlete_id AND p.slot='week' "
        "AND p.program_key=s.shape->>'current' "
        "WHERE s.athlete_id=%s AND s.domain='programs' AND s.source_md5=%s",
        (athlete, row.get("programs_md5")),
    )
    match = c.fetchone()
    if not match:
        return False, None
    shape = match["shape"] or {}
    if not shape.get("weeks") or not isinstance(shape.get("current"), str):
        return False, None
    return True, match["approval_id"]


def _matching_tables(c, athlete, row, domains):
    """{domain: (shape, tables)} for each group whose tables match `row`'s bot_state."""
    if not (row and domains and row.get("tables_ready")):
        return {}
    pairs = [(d, row.get(f"{d}_md5")) for d in domains]
    c.execute(
        f"SELECT s.domain, s.shape, {_TABLES} AS tables FROM {SYNC_TABLE} s "
        "WHERE s.athlete_id=%s AND (s.domain, s.source_md5) IN ("
        + ", ".join(["(%s, %s)"] * len(pairs))
        + ")",
        (athlete, *(v for pair in pairs for v in pair)),
    )
    return {r["domain"]: (r["shape"], r["tables"]) for r in c.fetchall()}


def _lay_over(state, found):
    """Put the matching groups' table contents where bot_state keeps them."""
    if "sessions" in found:
        shape, tables = found["sessions"]
        review = state.get("post_workout_review_v1")
        if shape.get("sessions") and isinstance(review, dict):
            review["sessions"] = tables["sessions"] or {}
    if "concerns" in found:
        shape, tables = found["concerns"]
        book = state.get("injury_phases_v1")
        if isinstance(book, dict):
            if shape.get("records"):
                book["records"] = tables["records"] or {}
            if shape.get("history"):
                book["history"] = tables["history"] or []
    if "programs" in found:
        shape, tables = found["programs"]
        for key, part in (
            ("approved_coaching_weeks", "weeks"),
            ("approved_program_history_v1", "history"),
        ):
            if shape.get(part) and key in state:
                state[key] = tables[part] or {}
        if "current" in shape and "current_approved_coaching_week" in state:
            state["current_approved_coaching_week"] = shape["current"]
    return state


def _plain(row):
    """The row without the md5 and tables_ready columns `_select` adds."""
    return {
        k: v for k, v in row.items() if k != "tables_ready" and not k.endswith("_md5")
    }


def _part(found, domain, part, fallback):
    """One table-held part of a group (weeks, history, sessions), else `fallback`."""
    if domain not in found or not found[domain][0].get(part):
        return fallback
    return found[domain][1][part] or {}


def read_state(c, athlete, missing=None):
    """The whole state. No row: raise `missing(MISSING)`, or return {} if missing is None."""
    row, found = _select(c, "state", (), athlete, DOMAINS)
    if not row:
        if missing is None:
            return {}
        raise missing(MISSING)
    return _lay_over(row["state"], found)


def read_key(c, athlete, key):
    """One top-level key; {} when the row or the key is absent or null."""
    row, found = _select(c, "state->%s AS value", (key,), athlete, _domains([key]))
    value = row and row["value"]
    return _lay_over({key: value}, found)[key] or {}


def goals(c, athlete):
    return read_key(c, athlete, "athlete_goals_v1")


def injury_phases(c, athlete):
    return read_key(c, athlete, "injury_phases_v1")


def active_concerns(c, athlete):
    """The active concerns, as decided by the injury phase tracker.

    The one function here that applies domain logic: it imports injury_phases
    lazily (injury_phases imports this module) so readers have a single call.

    Check-ins and the weekly planner read active concerns here. The
    `injuries`/`symptoms` queries read `injury_phases` once and apply the same
    `injury_phases.active_concerns`. injury_signal rows never form a separate
    active list.
    """
    from trainer.injury_phases import active_concerns as decide

    return decide(injury_phases(c, athlete))


def checkins(c, athlete):
    return read_key(c, athlete, "post_workout_review_v1")


_APPROVAL = (
    "state->'approved_coaching_weeks'->(state->>'current_approved_coaching_week')"
)


def approved_week(c, athlete):
    """The current approved week (whatever its status), or None."""
    row = _select_raw(c, f"{_APPROVAL} AS approval", (), athlete, ["programs"])
    if not row:
        return None
    matched = _matching_current_week(c, athlete, row)
    return matched[1] if matched is not None else row["approval"]


def approved_programs(c, athlete):
    """Every approved week plus the program history; {} when the row is absent."""
    row, found = _select(
        c,
        "state->'approved_coaching_weeks' AS weeks, state->'approved_program_history_v1' AS history",
        (),
        athlete,
        ["programs"],
    )
    if not row:
        return {}
    return {
        "weeks": _part(found, "programs", "weeks", row["weeks"]),
        "history": _part(found, "programs", "history", row["history"]),
    }


def run_review_inputs(c, athlete):
    """Approved weeks and check-in sessions for run reviews; {} when the row is absent."""
    row, found = _select(
        c,
        """state->'approved_coaching_weeks' AS approvals,
        state->'post_workout_review_v1'->'sessions' AS sessions""",
        (),
        athlete,
        ["programs", "sessions"],
    )
    if not row:
        return {}
    return {
        "approvals": _part(found, "programs", "weeks", row["approvals"]),
        "sessions": _part(found, "sessions", "sessions", row["sessions"]),
    }


def plan_snapshot(c, athlete):
    """The current approved week, pending publication, macrocycle and strategy ledger.

    Returns the row (keys approval, pending, macrocycle, strategy_ledger) or None.
    """
    row = _select_raw(
        c,
        f"{_APPROVAL} AS approval, state->'coaching_publication_v1'->'pending' AS pending, state->'athlete_goals_v1'->'macrocycle_plan' AS macrocycle, state->'training_strategy_v1' AS strategy_ledger",
        (),
        athlete,
        ["programs"],
    )
    if not row:
        return None
    matched = _matching_current_week(c, athlete, row)
    approval = matched[1] if matched is not None else row["approval"]
    return {**_plain(row), "approval": approval}


def handoff_journal(c, athlete, key, lock=False, missing=ValueError):
    """Handoffs and issues of the trainer journal; with lock, also the current approval id.

    lock=True takes the row lock for the rest of the transaction.
    """
    columns = "state#>%s AS handoffs,state#>%s AS issues"
    if lock:
        columns += f",{_APPROVAL}->>'approval_id' AS approval_id"
    row = _select_raw(
        c,
        columns,
        ([key, "handoffs"], [key, "issues"]),
        athlete,
        ["programs"] if lock else [],
        lock,
    )
    if not row:
        raise missing(MISSING)
    result = {"handoffs": row["handoffs"], "issues": row["issues"]}
    if lock:
        result["approval_id"] = row["approval_id"]
        matched, approval_id = _matching_current_approval_id(c, athlete, row)
        if matched and (approval_id is None or isinstance(approval_id, str)):
            # A non-string id keeps Postgres's own text for it (same value: the
            # md5 matched), rather than Python's JSON spelling.
            result["approval_id"] = approval_id
    return result


_REVIEW_PREFS = """CASE WHEN jsonb_typeof(b.state->'post_workout_review_v1')='object' THEN
    jsonb_strip_nulls(jsonb_build_object(
        'channel_id', b.state->'post_workout_review_v1'->'channel_id',
        'user_id', b.state->'post_workout_review_v1'->'user_id',
        'cursor', b.state->'post_workout_review_v1'->'cursor',
        'quiet_start', b.state->'post_workout_review_v1'->'quiet_start',
        'quiet_end', b.state->'post_workout_review_v1'->'quiet_end'
    ))
    ELSE b.state->'post_workout_review_v1' END"""

_REVIEW_META = """CASE WHEN jsonb_typeof(b.state->'post_workout_review_v1')='object' THEN
    (b.state->'post_workout_review_v1') - 'sessions'::text
    ELSE b.state->'post_workout_review_v1' END"""

_CURRENT_STR = (
    "CASE WHEN jsonb_typeof(b.state->'current_approved_coaching_week')='string' "
    "THEN b.state->>'current_approved_coaching_week' END"
)

_REVIEW_TABLES = """CASE s.domain
    WHEN 'sessions' THEN jsonb_build_object(
        'sessions', (SELECT jsonb_object_agg(session_id, body)
                     FROM checkin_session WHERE athlete_id=s.athlete_id))
    WHEN 'programs' THEN jsonb_build_object(
        'cur', (SELECT body FROM approved_program
                WHERE athlete_id=s.athlete_id AND slot='week'
                  AND program_key=s.shape->>'current'),
        'prev', (SELECT jsonb_build_object('key', program_key, 'value', body)
                 FROM approved_program
                 WHERE athlete_id=s.athlete_id AND slot='week'
                   AND program_key < (s.shape->>'current') COLLATE "C"
                   AND body->>'status'='approved'
                 ORDER BY program_key COLLATE "C" DESC LIMIT 1))
    END"""


def read_job_root(c, athlete, key, missing=ValueError):
    """Scoped state for periodic background jobs: one key, review prefs and zone schedule.

    Avoids transferring large unrelated blobs (handoffs, program history, check-in
    sessions) on every scheduled tick while keeping the exact shape `approved()`
    and `zone_at()` expect.
    """
    if key == "post_workout_review_v1" or _domains([key]):
        raise ValueError(f"unsupported_job_root_key:{key}")
    row = _select_raw(
        c,
        f"b.state->%s AS own, b.state ? 'post_workout_review_v1' AS has_review, "
        f"{_REVIEW_PREFS} AS review_prefs, "
        f"{_CURRENT_STR} AS current_week, "
        f"{_APPROVAL}->>'status' AS week_status, "
        f'{_APPROVAL}#>\'{{"implementation_state","publication_receipt","schedule"}}\' AS week_schedule',
        (key,),
        athlete,
        ["programs"],
    )
    if not row:
        if missing is None:
            return {}
        raise missing(MISSING)
    current = row.get("current_week")
    status = row.get("week_status")
    schedule = row.get("week_schedule")
    if row.get("tables_ready"):
        c.execute(
            f"SELECT s.shape, p.body->>'status' AS status, "
            "p.body#>'{implementation_state,publication_receipt,schedule}' AS schedule "
            f"FROM {SYNC_TABLE} s "
            "LEFT JOIN approved_program p "
            "ON p.athlete_id=s.athlete_id AND p.slot='week' "
            "AND p.program_key=s.shape->>'current' "
            "WHERE s.athlete_id=%s AND s.domain='programs' AND s.source_md5=%s",
            (athlete, row.get("programs_md5")),
        )
        match = c.fetchone()
        if match:
            shape = match["shape"] or {}
            if shape.get("weeks") and isinstance(shape.get("current"), str):
                current = shape["current"]
                status = match["status"]
                schedule = match["schedule"]
    root = {}
    if row.get("own") is not None:
        root[key] = row["own"]
    if row.get("has_review") or row.get("review_prefs") is not None:
        root["post_workout_review_v1"] = row["review_prefs"]
    if isinstance(current, str) and status is not None:
        week = {"status": status}
        if schedule is not None:
            week["implementation_state"] = {
                "publication_receipt": {"schedule": schedule}
            }
        root["current_approved_coaching_week"] = current
        root["approved_coaching_weeks"] = {current: week}
    return root


def read_review_root(c, athlete, missing=ValueError):
    """Scoped state for post_workout_review: review state, alerts, current and previous week.

    Transfers check-in sessions and active weeks once (from synced tables in one
    snapshot when in sync, else re-reading each unmatched group atomically from
    bot_state) without pulling handoffs or program history.
    """
    row = _select_raw(
        c,
        f"b.state ? 'post_workout_review_v1' AS has_review, "
        f"{_REVIEW_META} AS review_meta, "
        "COALESCE(jsonb_typeof(b.state->'post_workout_review_v1')='object' "
        "AND b.state->'post_workout_review_v1' ? 'sessions', false) AS has_sessions, "
        "b.state->'sync_alerts_v1' AS sync_alerts, "
        "b.state ? 'current_approved_coaching_week' AS has_current, "
        "b.state->'current_approved_coaching_week' AS current_week",
        (),
        athlete,
        ["sessions", "programs"],
    )
    if not row:
        if missing is None:
            return {}
        raise missing(MISSING)
    root = {}
    if row.get("sync_alerts") is not None:
        root["sync_alerts_v1"] = row["sync_alerts"]
    review = row.get("review_meta")
    has_review = bool(row.get("has_review") or review is not None)
    has_sessions = bool(row.get("has_sessions"))
    current = row.get("current_week")
    has_current = bool(row.get("has_current") or current is not None)

    sessions_loaded = not (has_sessions and isinstance(review, dict))
    programs_loaded = False
    weeks = {}

    if row.get("tables_ready"):
        c.execute(
            f"SELECT s.domain, s.shape, {_REVIEW_TABLES} AS data FROM {SYNC_TABLE} s "
            "WHERE s.athlete_id=%s AND ((s.domain='sessions' AND s.source_md5=%s) "
            "OR (s.domain='programs' AND s.source_md5=%s))",
            (athlete, row.get("sessions_md5"), row.get("programs_md5")),
        )
        synced = {
            r["domain"]: (r["shape"] or {}, r["data"] or {}) for r in c.fetchall()
        }
        if "sessions" in synced:
            shape, data = synced["sessions"]
            if shape.get("sessions") and isinstance(review, dict):
                review["sessions"] = data.get("sessions") or {}
                sessions_loaded = True
        if "programs" in synced:
            shape, data = synced["programs"]
            if "current" in shape:
                current = shape["current"]
                has_current = True
            if shape.get("weeks") and isinstance(current, str):
                if data.get("cur") is not None:
                    weeks[current] = data["cur"]
                prev = data.get("prev")
                if isinstance(prev, dict) and prev.get("key") is not None:
                    weeks[prev["key"]] = prev["value"]
            programs_loaded = True

    need_sessions = not sessions_loaded
    need_programs = not programs_loaded and isinstance(current, str)
    if need_sessions or need_programs:
        # Single bot_state snapshot for any unmatched domain so review_meta stays
        # consistent with sessions and current_week stays consistent with weeks.
        cols = []
        if need_sessions:
            cols.append(
                "b.state ? 'post_workout_review_v1' AS has_review, "
                "b.state->'post_workout_review_v1' AS review_full"
            )
        if need_programs:
            cols.append(
                "b.state ? 'current_approved_coaching_week' AS has_current, "
                "b.state->'current_approved_coaching_week' AS current_week, "
                f"{_APPROVAL} AS cur_week, "
                "(SELECT jsonb_build_object('key', e.key, 'value', e.value) "
                "FROM jsonb_each(CASE WHEN jsonb_typeof(b.state->'approved_coaching_weeks')='object' "
                "THEN b.state->'approved_coaching_weeks' ELSE '{}'::jsonb END) e "
                "WHERE jsonb_typeof(b.state->'current_approved_coaching_week')='string' "
                "AND e.key < (b.state->>'current_approved_coaching_week') COLLATE \"C\" "
                "AND e.value->>'status'='approved' "
                'ORDER BY e.key COLLATE "C" DESC LIMIT 1) AS prev_week'
            )
        c.execute(
            f"SELECT {', '.join(cols)} FROM bot_state b WHERE b.athlete_id=%s",
            (athlete,),
        )
        fb = c.fetchone()
        if fb:
            if need_sessions:
                has_review = bool(fb.get("has_review"))
                review = fb.get("review_full")
            if need_programs:
                has_current = bool(fb.get("has_current"))
                current = fb.get("current_week")
                weeks = {}
                if isinstance(current, str):
                    if fb.get("cur_week") is not None:
                        weeks[current] = fb["cur_week"]
                    prev = fb.get("prev_week")
                    if isinstance(prev, dict) and prev.get("key") is not None:
                        weeks[prev["key"]] = prev["value"]

    if has_review:
        root["post_workout_review_v1"] = review
    if has_current:
        root["current_approved_coaching_week"] = current
    if weeks:
        root["approved_coaching_weeks"] = weeks
    return root


# --- writes --------------------------------------------------------------------
#
# A write that touches a group returns whether migration 008 is applied, from the
# same statement; only then does it copy the group into its tables.

_RETURNING = f" RETURNING {_READY}"


def _ready_after_update(c, domains):
    if not domains:
        return False
    row = c.fetchone()  # None when no row was updated
    return bool(isinstance(row, dict) and row.get("tables_ready"))


def save_key(c, athlete, key, value, missing=ValueError):
    """Replace one top-level key, leaving every other key as currently committed."""
    domains = _domains([key])
    c.execute(
        "UPDATE bot_state SET state=jsonb_set(state, ARRAY[%s], %s::jsonb), updated_at=NOW() WHERE athlete_id=%s"
        + (_RETURNING if domains else ""),
        (key, json.dumps(value), athlete),
    )
    if c.rowcount != 1:
        raise missing(MISSING)
    if _ready_after_update(c, domains):
        _copy_to_tables(c, athlete, domains)


def merge_key(c, athlete, key, value):
    """Shallow-merge `value` into one top-level key (created if absent)."""
    domains = _domains([key])
    c.execute(
        """UPDATE bot_state SET state=jsonb_set(state,ARRAY[%s],
                COALESCE(state->%s,'{}'::jsonb)||%s::jsonb),updated_at=NOW() WHERE athlete_id=%s"""
        + (_RETURNING if domains else ""),
        (key, key, json.dumps(value), athlete),
    )
    if _ready_after_update(c, domains):
        _copy_to_tables(c, athlete, domains)


_ABSENT = object()


def merge_changes(base, current, value):
    """`value`, plus every change made to `current` since `base` was read.

    `base` is what a writer read, `value` what it now wants to write and `current`
    what is committed. Dicts merge key by key and lists keep `value` plus the
    items others added. Where both changed the same item, `value` wins, except
    that a deletion never wins over a change, and an outbox entry the app
    answered (expired with `answered_in_app`) wins over a `value` still pending,
    attempted or combined. That entry is also updated in `value` itself, so the job sees
    it was answered and doesn't send it; an entry already sent stays sent.
    """
    if value == base:
        return current
    if current == base:
        return value
    if isinstance(value, dict) and isinstance(current, dict):
        if (
            current.get("status") == "expired"
            and current.get("answered_in_app")
            and value.get("status") in ("pending", "attempted", "combined")
        ):
            value.update(status="expired", answered_in_app=current["answered_in_app"])
        base = base if isinstance(base, dict) else {}
        merged = {}
        for k in [*value, *(k for k in current if k not in value)]:
            item = merge_changes(
                base.get(k, _ABSENT), current.get(k, _ABSENT), value.get(k, _ABSENT)
            )
            if item is not _ABSENT:
                merged[k] = item
        return merged
    if isinstance(value, list) and isinstance(current, list):
        base = base if isinstance(base, list) else []
        return value + [x for x in current if x not in base and x not in value]
    return current if value is _ABSENT else value


def save_merged(c, athlete, key, base, value, missing=ValueError):
    """Save one key read as `base` under the row lock, keeping later commits by others."""
    row, found = _select(
        c, "state->%s AS value", (key,), athlete, _domains([key]), lock=True
    )
    if not row:
        raise missing(MISSING)
    current = _lay_over({key: row["value"]}, found)[key]
    save_key(c, athlete, key, merge_changes(base, current, value), missing)


def lock_state(c, athlete, missing=ValueError):
    """The whole state, row-locked until the transaction ends."""
    row, found = _select(c, "state", (), athlete, DOMAINS, lock=True)
    if not row:
        raise missing(MISSING)
    return _lay_over(row["state"], found)


def replace_state(c, athlete, state):
    """Write the whole state. Only valid after lock_state in the same transaction."""
    c.execute(
        "UPDATE bot_state SET state=%s::jsonb,updated_at=NOW() WHERE athlete_id=%s"
        + _RETURNING,
        (json.dumps(state), athlete),
    )
    if _ready_after_update(c, DOMAINS):
        _copy_to_tables(c, athlete, DOMAINS)


# --- copying into the tables ---------------------------------------------------


def _copy_to_tables(c, athlete, domains):
    """After a bot_state write: copy the groups it touched, without risking the write.

    The caller's UPDATE holds the row lock, so no other copy runs for this athlete.
    A failed copy leaves the old md5 in place, so reads use bot_state until the
    next write or backfill copies the group again.
    """
    c.execute("SAVEPOINT bot_state_tables")
    try:
        copy_domains(c, athlete, domains)
    except psycopg2.Error as exc:
        c.execute("ROLLBACK TO SAVEPOINT bot_state_tables")
        error = type(exc).__name__
        # The jobs turn logging off, so also note it where the dry run shows it.
        log.warning(
            "bot_state tables not updated for %s (%s); reads use bot_state until "
            "the next write or backfill: %s",
            athlete,
            ", ".join(domains),
            error,
        )
        _note_copy_failure(c, athlete, domains, error)
    else:
        c.execute("RELEASE SAVEPOINT bot_state_tables")


def _note_copy_failure(c, athlete, domains, error):
    """Record a failed copy on the groups' sync rows; never fails the write."""
    c.execute("SAVEPOINT bot_state_tables_note")
    try:
        c.execute(
            f"UPDATE {SYNC_TABLE} SET copy_error=%s, copy_failed_at=NOW() "
            "WHERE athlete_id=%s AND domain = ANY(%s)",
            (error, athlete, list(domains)),
        )
    except psycopg2.Error:
        c.execute("ROLLBACK TO SAVEPOINT bot_state_tables_note")
    else:
        c.execute("RELEASE SAVEPOINT bot_state_tables_note")


def copy_domains(c, athlete, domains, force=False):
    """Copy groups from the committed-or-own bot_state value into their tables.

    Hold the bot_state row lock first (an UPDATE or lock_state). Skips a group
    whose recorded md5 already matches unless force. Returns the groups copied.
    """
    c.execute(
        f"SELECT s.domain FROM {SYNC_TABLE} s JOIN bot_state b USING (athlete_id) "
        "WHERE s.athlete_id=%s AND s.source_md5 = CASE s.domain "
        + " ".join(f"WHEN '{d}' THEN {_md5(d)}" for d in DOMAINS)
        + " END",
        (athlete,),
    )
    in_sync = set() if force else {r["domain"] for r in c.fetchall()}
    copied = []
    for domain in domains:
        if domain in in_sync:
            continue
        for sql in _COPY[domain]:
            c.execute(sql, {"a": athlete})
        c.execute(
            f"INSERT INTO {SYNC_TABLE} (athlete_id, domain, source_md5, shape, synced_at) "
            f"SELECT b.athlete_id, %(d)s, {_md5(domain)}, {_SHAPE[domain]}, NOW() "
            "FROM bot_state b WHERE b.athlete_id=%(a)s "
            "ON CONFLICT (athlete_id, domain) DO UPDATE SET source_md5=EXCLUDED.source_md5, "
            "shape=EXCLUDED.shape, synced_at=EXCLUDED.synced_at, copy_error=NULL, "
            "copy_failed_at=NULL",
            {"a": athlete, "d": domain},
        )
        copied.append(domain)
    return copied


def _group(state, domain):
    """One group's value as callers see it, for comparing two reads."""
    if domain == "sessions":
        review = state.get("post_workout_review_v1")
        return review.get("sessions") if isinstance(review, dict) else None
    keys = DOMAIN_KEYS[domain]
    return {k: state[k] for k in keys if k in state}


def table_status(c, athlete):
    """Per group: what bot_state holds (counts) and whether the tables match it.

    status is 'in sync' (recorded md5 matches and the tables hold the same data),
    'differs' (md5 matches but a table row was changed outside state_store),
    'stale' (bot_state changed since the copy), 'not copied' (no sync row) or
    'tables missing' (migration 008 not applied). A failed copy since the last
    good one is reported as last_copy_error.
    """
    counts = ", ".join(
        f'{sql} AS "{d}:{name}"' for d in DOMAINS for name, sql in _COUNTS[d].items()
    )
    md5s = ", ".join(f"{_md5(d)} AS {d}_md5" for d in DOMAINS)
    c.execute(
        f"SELECT b.state, {counts}, {md5s} FROM bot_state b WHERE b.athlete_id=%s",
        (athlete,),
    )
    row = c.fetchone()
    if not row:
        return None
    synced, through_tables = {}, {}
    ready = tables_ready(c)
    if ready:
        c.execute(
            f"SELECT domain, source_md5, copy_error FROM {SYNC_TABLE} WHERE athlete_id=%s",
            (athlete,),
        )
        synced = {r["domain"]: r for r in c.fetchall()}
        through_tables = read_state(c, athlete)
    report = {}
    for d in DOMAINS:
        if not ready:
            status = "tables missing"
        elif d not in synced:
            status = "not copied"
        elif synced[d]["source_md5"] != row[f"{d}_md5"]:
            status = "stale"
        elif _group(through_tables, d) != _group(row["state"], d):
            status = "differs"
        else:
            status = "in sync"
        report[d] = {
            "status": status,
            "counts": {name: row[f"{d}:{name}"] for name in _COUNTS[d]},
        }
        if synced.get(d) and synced[d]["copy_error"]:
            report[d]["last_copy_error"] = synced[d]["copy_error"]
    return report


def backfill(c, athlete):
    """Copy all three groups for one athlete from bot_state, then check the result.

    Takes the row lock first, so it waits for any writer and no write lands
    between the copy and the check. Raises RuntimeError (and the caller's
    transaction rolls back) unless reading through the tables returns exactly
    what bot_state holds. Returns table_status afterwards.
    """
    c.execute("SELECT state FROM bot_state WHERE athlete_id=%s FOR UPDATE", (athlete,))
    row = c.fetchone()
    if not row:
        raise ValueError(MISSING)
    copy_domains(c, athlete, DOMAINS, force=True)
    status = table_status(c, athlete)
    stale = [d for d, s in status.items() if s["status"] != "in sync"]
    read = read_state(c, athlete)
    # Same values and the same key order as bot_state's own JSON.
    if stale or read != row["state"] or json.dumps(read) != json.dumps(row["state"]):
        raise RuntimeError(
            f"backfill check failed for {athlete}: "
            + (f"not in sync: {', '.join(stale)}" if stale else "tables differ")
        )
    return status


# --- transaction helpers -----------------------------------------------------


class Locked:
    """The row-locked state inside one transaction (see `locked`)."""

    def __init__(self, cursor, athlete, state):
        self.cursor, self.athlete, self.state = cursor, athlete, state

    def replace(self, state):
        replace_state(self.cursor, self.athlete, state)


def ensure_row(c, athlete):
    """Create an empty state for an existing athlete that has none. No-op otherwise."""
    c.execute(
        "INSERT INTO bot_state (athlete_id) SELECT athlete_id FROM athlete "
        "WHERE athlete_id=%s ON CONFLICT (athlete_id) DO NOTHING",
        (athlete,),
    )


@contextmanager
def locked(db, athlete, missing=ValueError, create=False):
    """One transaction holding the row lock; `.state` is the value read under it.

    `.cursor` is the same transaction, for any other reads that must agree with it.
    With `create`, an athlete without a row gets an empty one first.
    """
    with db.get_cursor() as c:
        if create:
            ensure_row(c, athlete)
        yield Locked(c, athlete, lock_state(c, athlete, missing))


class StateStore:
    """Per-call transactions over one athlete's state.

    `missing` is the exception type raised when the athlete has no bot_state row.
    `create` makes `locked` create an empty row instead (see `ensure_row`).
    """

    def __init__(self, db, athlete, missing=ValueError, create=False):
        self.db, self.athlete, self.missing = db, athlete, missing
        self.create = create

    def state(self):
        with self.db.get_cursor() as c:
            return read_state(c, self.athlete, self.missing)

    def job_root(self, key):
        with self.db.get_cursor() as c:
            return read_job_root(c, self.athlete, key, self.missing)

    def review_root(self):
        with self.db.get_cursor() as c:
            return read_review_root(c, self.athlete, self.missing)

    def save(self, key, value):
        with self.db.get_cursor() as c:
            save_key(c, self.athlete, key, value, self.missing)

    def save_merged(self, key, base, value):
        with self.db.get_cursor() as c:
            save_merged(c, self.athlete, key, base, value, self.missing)

    def locked(self):
        return locked(self.db, self.athlete, self.missing, self.create)
