"""Which machine ran each scheduled job, and GitHub Actions as fallback.

Each real run of the check-in job (`checkins`, scripts/run_workout_reviews.py) and
of ingestion (`ingestion`, cloud_ingestion.py) adds a row to `job_heartbeat`
(migrations/007_job_heartbeat.sql): the machine from TRAINER_RUNNER (`pi`,
`github`, `github_manual` for a hand-started workflow; anything else is `unknown`
and never counts as the Pi), when it ran,
and whether it worked.

Before installing anything, the GitHub workflows run scripts/pi_recently_ran.py,
which uses `pi_recent` here and skips the run when the Pi has done that job
successfully within its window. Any doubt means GitHub runs, as before the Pi.

The check-in job (on either machine) also calls `failover_tick`, which sends one
Discord message when GitHub takes over a job the Pi had been running and one when
the Pi has them all back. Its state is the `pi_fallback_v1` bot_state key.

The top half is standard library only: the skip script runs with just a Postgres
driver installed.
"""

from datetime import datetime, timedelta, timezone
import os
import uuid
from trainer import settings

UTC = timezone.utc
JOBS = ("checkins", "ingestion")
# github_manual: a workflow someone started by hand. It is never a takeover.
RUNNERS = ("pi", "github", "github_manual")
KEY = "pi_fallback_v1"

# The Pi runs check-ins every 15 minutes, so 45 minutes is three missed runs.
CHECKINS_WINDOW = timedelta(minutes=45)
# Ingestion is scheduled at 01:23 and 13:23 UTC (the Pi timer and ingestion.yml).
INGESTION_SLOTS_UTC = ((1, 23), (13, 23))
INGESTION_GRACE = timedelta(hours=2)
# A run a few minutes before its slot (timer jitter) still counts for that slot.
INGESTION_EARLY = timedelta(minutes=10)


def runner():
    """This machine's name from TRAINER_RUNNER; unset or anything else is `unknown`."""
    value = os.environ.get("TRAINER_RUNNER", "").strip().lower()
    return value if value in RUNNERS else "unknown"


def last_due_slot(now):
    """The latest ingestion slot whose 2-hour grace has already passed."""
    cutoff = now - INGESTION_GRACE
    day = cutoff.date()
    for offset in range(3):
        d = day - timedelta(days=offset)
        for hour, minute in sorted(INGESTION_SLOTS_UTC, reverse=True):
            slot = datetime(d.year, d.month, d.day, hour, minute, tzinfo=UTC)
            if slot <= cutoff:
                return slot
    raise ValueError("no_ingestion_slot")


def pi_due_since(job, now):
    """The Pi's latest success must be at or after this time for GitHub to skip."""
    if job == "checkins":
        return now - CHECKINS_WINDOW
    if job == "ingestion":
        # Until a slot's grace has passed the Pi isn't late for it, so the previous
        # slot is the one it must have done.
        return last_due_slot(now) - INGESTION_EARLY
    raise ValueError("unknown_job")


def pi_recent(last_pi_success, now, job):
    """True only when the Pi did `job` successfully within its window."""
    return last_pi_success is not None and last_pi_success >= pi_due_since(job, now)


LAST_PI_SUCCESS_SQL = """
SELECT max(finished_at) AS last_success, now() AS now FROM job_heartbeat
WHERE athlete_id=%s AND job=%s AND runner='pi' AND succeeded
"""


def check_pi_recent(cur, job, athlete=None):
    """Read the Pi's last success with the database clock; errors propagate."""
    athlete = athlete or settings.athlete_id()
    if job not in JOBS:
        raise ValueError("unknown_job")
    cur.execute(LAST_PI_SUCCESS_SQL, (athlete, job))
    last, now = cur.fetchone()
    return pi_recent(last, now, job)


def record(db, job, started_at, succeeded, athlete=None):
    """Add this run's row. Never raises: a missing heartbeat must not fail the job."""
    try:
        athlete = athlete or settings.athlete_id()
        with db.get_cursor() as c:
            c.execute(
                """INSERT INTO job_heartbeat
                   (athlete_id, job, runner, started_at, finished_at, succeeded)
                   VALUES (%s, %s, %s, %s, now(), %s)""",
                (athlete, job, runner(), started_at, bool(succeeded)),
            )
        return "recorded"
    except Exception as exc:  # noqa: BLE001 - a heartbeat failure must not fail the job
        return "failed_" + type(exc).__name__


# --- failover alerts (the check-in job only) ---------------------------------

SUMMARY_SQL = """
SELECT job, runner, min(started_at) AS first_run, max(started_at) AS last_run,
       max(finished_at) FILTER (WHERE succeeded) AS last_success
FROM job_heartbeat WHERE athlete_id=%s AND runner IN ('pi','github')
GROUP BY job, runner
"""


def taken_over(rows, already=()):
    """Jobs whose latest GitHub run came after the Pi's last success, when the Pi
    was already outside its window at that run's start.

    Rows are SUMMARY_SQL results. GitHub runs from before the Pi's first run of a
    job don't count, so setting up the Pi never looks like a takeover. A job the
    Pi has never run is GitHub's as before, not a takeover. A GitHub run while the
    Pi was within its window (a failed skip check, a lock race) isn't one either.
    When the Pi actually ran on schedule (just failed) and GitHub's fallback run
    also failed, it's a shared upstream failure rather than a Pi takeover. That
    never ends a takeover in `already`: only a Pi success does.
    """
    by = {(r["job"], r["runner"]): r for r in rows}
    jobs = []
    for job in JOBS:
        pi, gh = by.get((job, "pi")), by.get((job, "github"))
        if not pi or not gh:
            continue
        if gh["last_run"] > (pi["last_success"] or pi["first_run"]) and not pi_recent(
            pi["last_success"], gh["last_run"], job
        ):
            pi_ran_on_time = pi_recent(pi["last_run"], gh["last_run"], job)
            gh_succeeded = (
                gh["last_success"] is not None and gh["last_success"] >= gh["last_run"]
            )
            if pi_ran_on_time and not gh_succeeded and job not in already:
                continue
            jobs.append(job)
    return jobs


def pi_has_run(rows):
    return any(r["runner"] == "pi" for r in rows)


def transition(state, rows, now):
    """New state after this observation; only a change of mode queues a message."""
    if not state:
        if not pi_has_run(rows):
            return None  # No Pi yet: GitHub runs as it always has, nothing to say.
        state = dict(version=1, mode="pi", changed_at=now.isoformat(), alert=None)
    state = dict(state)
    already = state.get("jobs") or () if state["mode"] == "github" else ()
    jobs = taken_over(rows, already)
    mode = "github" if jobs else "pi"
    if mode == state["mode"]:
        if mode == "github" and state.get("jobs") != jobs:
            state["jobs"] = jobs
            alert = state.get("alert")
            if alert and alert["delivery"] == "pending":
                state["alert"] = dict(alert, jobs=jobs)
        return state
    alert = state.get("alert")
    state.update(mode=mode, changed_at=now.isoformat(), jobs=jobs)
    if alert and alert["delivery"] == "pending":
        # The athlete never heard about the change this undoes, so neither message is due.
        state["alert"] = None
        return state
    state["alert"] = dict(
        kind="takeover" if mode == "github" else "back",
        jobs=jobs,
        nonce=uuid.uuid4().hex[:25],
        delivery="pending",
        created_at=now.isoformat(),
    )
    return state


JOB_NAMES = {"checkins": "check-ins", "ingestion": "Hevy and Apple Health imports"}


def alert_text(alert):
    if alert["kind"] == "takeover":
        names = " and ".join(JOB_NAMES[j] for j in alert["jobs"])
        return (
            f"The Pi missed its runs ({names}); GitHub took over. "
            "Those jobs carry on from GitHub, often hours late, until the Pi is back."
        )
    return (
        "The Pi is running the trainer's jobs again; GitHub has stopped running them."
    )


def send(api, alert):
    """POST once with a Discord nonce; only the takeover message mentions the athlete."""
    mention = alert["kind"] == "takeover"
    return api.request(
        "POST",
        f"/channels/{api.channel}/messages",
        json={
            "content": (f"<@{api.user}> " if mention else "") + alert_text(alert),
            "nonce": alert["nonce"],
            "enforce_nonce": True,
            "allowed_mentions": {
                "parse": [],
                "users": [api.user] if mention else [],
                "replied_user": False,
            },
            "embeds": [{"footer": {"text": "PT pi fallback " + alert["nonce"]}}],
        },
    )


def deliver(state, api, save, now, zone, quiet_start=22, quiet_end=8):
    """Send a pending message outside quiet hours; never POST the same one twice."""
    from zoneinfo import ZoneInfo

    alert = (state or {}).get("alert")
    if not alert or alert["delivery"] != "pending":
        return "none"
    hour = now.astimezone(ZoneInfo(zone)).hour
    if hour >= quiet_start or hour < quiet_end:
        return "quiet_hours"
    alert.update(delivery="attempted", attempted_at=now.isoformat())
    save(state)  # The claim commits before the network write.
    try:
        message = send(api, alert)
    except Exception as exc:  # noqa: BLE001 - any send error is kept as pending or uncertain, never lost
        # A definite rate limit is retried next run; anything else may have posted.
        alert["delivery"] = "pending" if str(exc) == "discord_http_429" else "uncertain"
        save(state)
        return alert["delivery"]
    alert.update(delivery="sent", message_id=message.get("id"), sent_at=now.isoformat())
    save(state)
    return "sent"


def summary(db, athlete=None):
    athlete = athlete or settings.athlete_id()
    from psycopg2.extras import RealDictCursor

    with db.get_cursor(cursor_factory=RealDictCursor) as c:
        c.execute(SUMMARY_SQL, (athlete,))
        return [dict(r) for r in c.fetchall()]


def failover_tick(db, api, athlete=None, now=None, dry_run=False):
    """One observation: update pi_fallback_v1 and send at most one message."""
    athlete = athlete or settings.athlete_id()
    from trainer.state_store import StateStore
    from trainer.trainer_core import approved, zone_at

    now = now or datetime.now(UTC)
    store = StateStore(db, athlete)
    root = store.job_root(KEY)
    state = transition(root.get(KEY), summary(db, athlete), now)
    if state is None:
        return dict(status="no_pi")
    if dry_run:
        return dict(status="dry_run", mode=state["mode"])
    if state != root.get(KEY):
        store.save(KEY, state)
    prefs = root.get("post_workout_review_v1", {})
    delivery = deliver(
        state,
        api,
        lambda s: store.save(KEY, s),
        now,
        zone_at(approved(root), now),
        prefs.get("quiet_start", 22),
        prefs.get("quiet_end", 8),
    )
    return dict(status="completed", mode=state["mode"], delivery=delivery)
