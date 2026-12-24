"""Quiet, durable source-sync incidents. No coaching or scheduler changes."""

import copy
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from trainer.discord_checkins import identity

# Strict: alert state only holds times this module wrote, plus the CLI --until.
from trainer.trainer_core import approved, aware_instant as instant, zone_at
from trainer.state_store import StateStore
from trainer import settings

KEY = "sync_alerts_v1"
UTC = timezone.utc
SOURCES = ("healthkit", "hevy")
SERVER_FAILURE_ERRORS = ("import_failed", "service_unavailable", "schema_mismatch")
HEALTHKIT_SERVER_FAILURE_MIN = 2
# One upload retries within seconds, so a brief fault can log several failures.
HEALTHKIT_SERVER_FAILURE_MINUTES = 5
# Shorter than the worker's 15-minute interval, so the next check confirms even
# when it starts a few seconds early.
HEALTHKIT_CONFIRM = timedelta(minutes=10)
DEFAULT_HEALTHKIT_WAKING_HOURS = 8
HEVY_CONFIRM = timedelta(hours=6)
QUIET_START, QUIET_END = 22, 8


def healthkit_waking_hours():
    """Waking hours without a fresh export before HealthKit counts as stale."""
    try:
        configured = settings.get("health", "stale_waking_hours")
    except settings.SettingsError:
        return DEFAULT_HEALTHKIT_WAKING_HOURS
    if isinstance(configured, int) and configured >= 1:
        return configured
    return DEFAULT_HEALTHKIT_WAKING_HOURS


def waking_hours(start, end, zone, quiet_start=QUIET_START, quiet_end=QUIET_END):
    """Hours between two instants that fall outside quiet hours in zone.

    A locked phone rarely uploads overnight, so counting only waking hours allows
    a short limit that a normal night never reaches.
    """
    tz = ZoneInfo(zone)
    day = start.astimezone(tz).replace(hour=0, minute=0, second=0, microsecond=0)
    total = timedelta()
    while day <= end:
        # Wall-clock arithmetic in tz, compared in UTC so DST days stay correct.
        opens = max((day + timedelta(hours=quiet_end)).astimezone(UTC), start)
        closes = min((day + timedelta(hours=quiet_start)).astimezone(UTC), end)
        total += max(closes - opens, timedelta())
        day += timedelta(days=1)
    return total.total_seconds() / 3600


def new_state(now, channel, user):
    return dict(
        version=1,
        enabled=True,
        enabled_at=now.isoformat(),
        channel_id=str(channel),
        user_id=str(user),
        offline_until=None,
        incidents={},
        history=[],
        sequence=0,
    )


def set_offline(state, until, now):
    state = copy.deepcopy(state)
    end = instant(until) if until else None
    if end and end <= now:
        raise ValueError("offline_until_must_be_future")
    state["offline_until"] = end.isoformat() if end else None
    if end:
        # Clear immediately: there may be no worker observation during the snooze.
        for source, incident in list(state["incidents"].items()):
            if incident["delivery"] == "pending":
                state["history"].append(incident)
                del state["incidents"][source]
    return state


def newly_silent(incident, observation):
    """True when the phone uploaded after the last ping and went silent again.

    That is a new outage and gets its own ping. A server fault that comes and
    goes still only edits the existing message.
    """
    stamp = observation.get("last_success")
    if incident["delivery"] != "sent" or not observation.get("silent") or not stamp:
        return False
    pinged = incident.get("pinged_success") or incident.get("last_success")
    return not pinged or instant(stamp) > instant(pinged)


def server_is_failing(row):
    """Repeated server-side failures that outlast one upload's quick retries.

    A schema mismatch never clears by itself, so it needs no elapsed time.
    """
    return row.get("server_failures", 0) >= HEALTHKIT_SERVER_FAILURE_MIN and bool(
        row.get("schema_mismatch")
        or (row.get("server_failure_minutes") or 0) >= HEALTHKIT_SERVER_FAILURE_MINUTES
    )


def still_missing(incident, stamp):
    """True when an alert went out and no newer export has arrived since.

    Only a newer export resolves a sent alert: a snooze, a time-zone change or new
    quiet hours can lower the waking-hours count without any data arriving.
    """
    if not incident or incident["delivery"] == "pending":
        return False
    alerted = incident.get("last_success")
    return not stamp or bool(alerted and instant(stamp) <= instant(alerted))


def observe(
    rows,
    state,
    now,
    *,
    zone="America/Los_Angeles",
    quiet_start=QUIET_START,
    quiet_end=QUIET_END,
    healthkit_limit=DEFAULT_HEALTHKIT_WAKING_HOURS,
):
    """No workout/metric values participate; zero-new-row imports are successes."""
    result = {}
    for source in SOURCES:
        row = rows[source]
        stamp = row.get("last_success")
        last = instant(stamp) if stamp else instant(state["enabled_at"])
        if last > now:
            result[source] = dict(
                health="unknown", cause="future_timestamp", last_success=stamp
            )
            continue
        age = (now - last).total_seconds() / 3600
        if source == "healthkit":
            server_failing = server_is_failing(row)
            # Planned offline time never counts toward the limit.
            offline = state.get("offline_until")
            since = max(last, instant(offline)) if offline else last
            awake = waking_hours(since, now, zone, quiet_start, quiet_end)
            silent = awake >= healthkit_limit
            stale = (
                silent
                or server_failing
                or still_missing(state["incidents"].get(source), stamp)
            )
            cause = (
                "import_failure"
                if server_failing
                else (row.get("failure_kind") or "upload_missing")
            )
        else:
            silent = False
            stale = age >= 24 and row.get("failures", 0) >= 2
            cause = "server_sync"
        # Absent Hevy attempts are not proof of a source failure or a missed workout.
        unknown = source == "hevy" and age >= 24 and row.get("failures", 0) < 2
        result[source] = dict(
            health="unknown" if unknown else "stale" if stale else "healthy",
            cause=cause,
            last_success=stamp,
            silent=silent,
        )
    return result


def evaluate(state, observations, now):
    state = copy.deepcopy(state)
    offline = state.get("offline_until") and now < instant(state["offline_until"])
    for source in SOURCES:
        o = observations[source]
        incident = state["incidents"].get(source)
        if o["health"] == "unknown":
            # Cannot accumulate persistence/healthy evidence across an unknown interval.
            if incident:
                incident["healthy_since"] = None
                incident["observed_health"] = "unknown"
                incident["recovery_pending"] = False
                incident["relapse_pending"] = False
                if incident["delivery"] == "pending":
                    incident["currently_stale"] = False
                    incident["confirmed"] = False
                    incident["first_seen"] = None
            continue
        if o["health"] == "healthy":
            if incident:
                incident["currently_stale"] = False
                incident["observed_health"] = "healthy"
                if not incident.get("healthy_since"):
                    incident["healthy_since"] = now.isoformat()
                # Recovery cancels an unsent suspicion; an ambiguous POST must still reconcile.
                if incident["delivery"] == "pending":
                    state["history"].append(incident)
                    del state["incidents"][source]
                else:
                    incident["recovery_pending"] = (
                        incident["delivery"] == "sent"
                        and incident.get("message_state") != "recovered"
                    )
                    if (
                        now - instant(incident["healthy_since"]) >= timedelta(hours=24)
                        and incident["delivery"] == "sent"
                        and not incident.get("recovery_pending")
                    ):
                        state["history"].append(incident)
                        del state["incidents"][source]
            continue
        if offline:
            # Do not let planned offline time count toward failure confirmation.
            if incident and incident["delivery"] == "pending":
                state["history"].append(incident)
                del state["incidents"][source]
            continue
        if incident and newly_silent(incident, o):
            state["history"].append(incident)
            incident = None
        if incident is None:
            state["sequence"] += 1
            key = source + ":" + str(state["sequence"]) + ":" + now.isoformat()
            incident = dict(
                id=identity(key),
                source=source,
                first_seen=now.isoformat(),
                delivery="pending",
                confirmed=False,
            )
            state["incidents"][source] = incident
        # A brief recovery never rearms a sent incident or produces a second ping.
        incident.update(
            currently_stale=True,
            observed_health="stale",
            healthy_since=None,
            recovery_pending=False,
            cause=o["cause"],
            last_success=o.get("last_success"),
            last_observed_at=now.isoformat(),
        )
        if not incident.get("first_seen"):
            incident["first_seen"] = now.isoformat()
        incident["relapse_pending"] = (
            incident["delivery"] == "sent"
            and incident.get("message_state") == "recovered"
        )
        confirm_window = HEALTHKIT_CONFIRM if source == "healthkit" else HEVY_CONFIRM
        if now - instant(incident["first_seen"]) >= confirm_window:
            incident["confirmed"] = True
    state["last_checked_at"] = now.isoformat()
    return state


def alert_text(incident, zone):
    last = incident.get("last_success")
    when = (
        instant(last).astimezone(ZoneInfo(zone)).strftime("%b %d, %I:%M %p %Z")
        if last
        else "not yet recorded"
    )
    if incident["source"] == "hevy":
        return (
            f"Your trainer has repeatedly failed to sync Hevy. Last successful sync: {when}. "
            "Recent lifting logs may be missing. This is a server-side sync problem; "
            "ask the coaching session to inspect the Hevy connection. You do not need to log another workout. Your saved program is unaffected."
        )
    if incident["cause"] == "import_failure":
        action = "Uploads reached the server, but importing failed. Ask the coaching session to inspect the trainer import service; no phone troubleshooting is needed yet."
    elif incident["cause"] == "upload_rejected":
        action = "An upload was rejected. Open HealthKit Sync, try “Sync & Upload to Trainer,” and share any error with the coaching session if it persists."
    else:
        action = (
            "When convenient, open HealthKit Sync and tap “Sync & Upload to Trainer.”"
        )
    return (
        f"Your trainer is missing fresh HealthKit data. Last successfully imported export: {when}. "
        f"Recent activity may be missing. {action} Your saved program is unaffected."
    )


def marker(incident):
    return "PT sync alert " + incident["id"]


class AlertAPI:
    """Use the existing authenticated client, with a separate durable message marker."""

    def __init__(self, api):
        self.api = api

    def check(self):
        self.api.check()

    def find(self, incident):
        rows = self.api.messages(incident["history_after"])
        found = [
            m
            for m in rows
            if str(m.get("author", {}).get("id")) == str(self.api.bot_id)
            and any(
                e.get("footer", {}).get("text") == marker(incident)
                for e in m.get("embeds", [])
            )
        ]
        if len(found) > 1:
            raise RuntimeError("duplicate_alert_messages")
        return found[0] if found else None

    def cursor(self):
        rows = self.api.request(
            "GET", f"/channels/{self.api.channel}/messages", params={"limit": 1}
        )
        return rows[0]["id"] if rows else "0"

    def send(self, incident, content):
        return self.api.request(
            "POST",
            f"/channels/{self.api.channel}/messages",
            json={
                "content": f"<@{self.api.user}> " + content,
                "nonce": incident["id"],
                "enforce_nonce": True,
                "allowed_mentions": {
                    "parse": [],
                    "users": [self.api.user],
                    "replied_user": False,
                },
                "embeds": [{"footer": {"text": marker(incident)}}],
            },
        )

    def update(self, incident, recovered=True):
        return self.api.request(
            "PATCH",
            f"/channels/{self.api.channel}/messages/{incident['message_id']}",
            json={
                "content": (
                    "Resolved: the trainer is receiving fresh "
                    + (
                        "HealthKit data"
                        if incident["source"] == "healthkit"
                        else "Hevy syncs"
                    )
                    + " again."
                )
                if recovered
                else "This sync issue has returned. " + incident["content"],
                "allowed_mentions": {"parse": [], "users": [], "replied_user": False},
                "embeds": [{"footer": {"text": marker(incident)}}],
            },
        )


def deliver(state, api, save, now, zone, quiet_start=QUIET_START, quiet_end=QUIET_END):
    hour = now.astimezone(ZoneInfo(zone)).hour
    quiet = hour >= quiet_start or hour < quiet_end
    offline = state.get("offline_until") and now < instant(state["offline_until"])
    sent = recovered = uncertain = 0
    for i in state["incidents"].values():
        if i["delivery"] in ("attempted", "uncertain"):
            found = api.find(i)
            if found:
                i.update(delivery="sent", message_id=found["id"], message_state="alert")
                if i.get("observed_health") == "healthy":
                    i["recovery_pending"] = True
                save(state)
            else:
                i["delivery"] = "uncertain"
                uncertain += 1
                save(state)
                continue  # An absent history match never proves that a POST failed.
        if i.get("recovery_pending") and i["delivery"] == "sent":
            # PATCH is idempotent and removes all mentions. Retry safely after a timeout.
            api.update(i)
            i.update(
                recovery_pending=False,
                message_state="recovered",
                recovery_edited_at=now.isoformat(),
            )
            save(state)
            recovered += 1
        if (
            i.get("relapse_pending")
            and i["delivery"] == "sent"
            and i.get("currently_stale")
        ):
            i["content"] = alert_text(i, zone)
            api.update(i, recovered=False)
            i.update(relapse_pending=False, message_state="alert")
            save(state)
        if (
            i["delivery"] != "pending"
            or not i.get("confirmed")
            or not i.get("currently_stale")
            or quiet
            or offline
        ):
            continue
        i.update(
            delivery="attempted",
            history_after=api.cursor(),
            pinged_success=i.get("last_success"),
            attempted_at=now.isoformat(),
        )
        i["content"] = alert_text(i, zone)
        save(state)  # Durable claim commits before any network write.
        try:
            message = api.send(i, i["content"])
        except Exception as exc:  # noqa: BLE001 - any send error is kept as pending or uncertain, never lost
            i["delivery"] = "pending" if str(exc) == "discord_http_429" else "uncertain"
            if i["delivery"] == "uncertain":
                uncertain += 1
            save(state)
            continue
        i.update(
            delivery="sent",
            message_id=message["id"],
            message_state="alert",
            sent_at=now.isoformat(),
        )
        save(state)
        sent += 1
    return dict(sent=sent, recovery_edits=recovered, uncertain=uncertain)


class AlertStore:
    def __init__(self, db, athlete=None):
        self.db, self.athlete = db, athlete or settings.athlete_id()

    def root(self):
        return StateStore(self.db, self.athlete).job_root(KEY)

    def save(self, state):
        StateStore(self.db, self.athlete).save(KEY, state)

    def evidence(self):
        with self.db.get_cursor() as c:
            c.execute(
                """SELECT max(generated_at) AS last_success, max(completed_at) AS last_import
                         FROM health_upload_receipt
                         WHERE athlete_id=%s AND result->>'status'='completed'""",
                (self.athlete,),
            )
            apple = dict(c.fetchone() or {})
            # A retried batch keeps its generated_at, so failures are counted from
            # when the last import landed, not from when that export was made.
            last_import = apple.pop("last_import", None)
            if apple.get("last_success"):
                apple["last_success"] = apple["last_success"].isoformat()
            c.execute(
                """SELECT CASE WHEN error_message IN ('import_failed','service_unavailable','schema_mismatch') THEN 'import_failure'
                                    ELSE 'upload_rejected' END AS failure_kind
                         FROM sync_run WHERE athlete_id=%s AND source='apple_health' AND trigger_type='direct_upload'
                         AND status='failed' AND finished_at > COALESCE(%s::timestamptz, '-infinity'::timestamptz)
                         ORDER BY finished_at DESC LIMIT 1""",
                (self.athlete, last_import),
            )
            apple.update(c.fetchone() or {})
            c.execute(
                """SELECT count(*) AS server_failures,
                         EXTRACT(EPOCH FROM max(finished_at)-min(finished_at))/60 AS server_failure_minutes,
                         COALESCE(bool_or(error_message='schema_mismatch'), false) AS schema_mismatch
                         FROM sync_run WHERE athlete_id=%s AND source='apple_health' AND trigger_type='direct_upload'
                         AND status='failed'
                         AND error_message IN ('import_failed','service_unavailable','schema_mismatch')
                         AND finished_at > COALESCE(%s::timestamptz, '-infinity'::timestamptz)""",
                (self.athlete, last_import),
            )
            apple.update(c.fetchone() or {})
            c.execute(
                """SELECT max(finished_at) FILTER (WHERE status='completed') AS last_success
                         FROM sync_run WHERE athlete_id=%s AND source='hevy' """,
                (self.athlete,),
            )
            hevy = dict(c.fetchone())
            if hevy.get("last_success"):
                hevy["last_success"] = hevy["last_success"].isoformat()
            c.execute(
                """SELECT count(*) AS failures FROM sync_run WHERE athlete_id=%s AND source='hevy' AND status='failed'
                         AND finished_at > COALESCE(%s::timestamptz, '-infinity'::timestamptz)""",
                (self.athlete, hevy.get("last_success")),
            )
            hevy.update(c.fetchone())
            return dict(healthkit=apple, hevy=hevy)


def tick(store, api, now=None, dry_run=False):
    now = now or datetime.now(UTC)
    root = store.root()
    state = root.get(KEY)
    if not state or not state.get("enabled"):
        return dict(status="disabled")
    if state["channel_id"] != api.channel or state["user_id"] != api.user:
        raise ValueError("discord_scope_mismatch")
    zone = zone_at(approved(root), now)
    prefs = root.get("post_workout_review_v1", {})
    quiet_start = prefs.get("quiet_start", QUIET_START)
    quiet_end = prefs.get("quiet_end", QUIET_END)
    observations = observe(
        store.evidence(),
        state,
        now,
        zone=zone,
        quiet_start=quiet_start,
        quiet_end=quiet_end,
        healthkit_limit=healthkit_waking_hours(),
    )
    next_state = evaluate(state, observations, now)
    if dry_run:
        return dict(
            status="dry_run", observations=observations, state=next_state, zone=zone
        )
    store.save(next_state)
    if not next_state["incidents"]:
        return dict(status="completed", sent=0, recovery_edits=0, uncertain=0)
    client = AlertAPI(api)
    client.check()
    result = deliver(
        next_state,
        client,
        store.save,
        now,
        zone,
        quiet_start,
        quiet_end,
    )
    return dict(
        status="attention_required" if result["uncertain"] else "completed", **result
    )
