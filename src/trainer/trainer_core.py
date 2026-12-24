"""Small shared helpers: timestamps, workout kinds and the approved week's time zones.

Pure functions with no Discord, database or network dependencies, so metrics,
adherence, alerts and the check-in bot can all use them without importing each other.
"""

from datetime import datetime, timezone
from zoneinfo import ZoneInfo

UTC = timezone.utc

LIFT_SOURCES = ("opentrainer", "hevy")


def is_lift_source(source):
    return source in LIFT_SOURCES


def lift_source_priority(source):
    """Structured lift sources sort ahead of Apple Health; native opentrainer wins ties."""
    if source == "opentrainer":
        return 0
    if source == "hevy":
        return 1
    return 2


NAIVE_POLICIES = ("accept", "reject")


def instant(value, *, naive="accept"):
    """Parse an ISO-8601 string (``Z`` allowed) or pass a datetime through.

    ``naive`` says what to do with a time that has no time zone:

    - ``"accept"`` returns it naive, unchanged. The default, because metrics,
      adherence and the workout review read HealthKit, Hevy and Calendar times
      whose offsets this code doesn't control, and they have always been accepted.
    - ``"reject"`` raises ``ValueError("aware_time_required")``. Used where every
      input is a time this code wrote itself or a Discord timestamp (both always
      carry an offset), so a naive one means corrupt state or a bad argument and
      comparing it against an aware ``now`` would silently misbehave.
    """
    if naive not in NAIVE_POLICIES:
        raise ValueError("naive must be one of " + ", ".join(NAIVE_POLICIES))
    result = (
        value
        if isinstance(value, datetime)
        else datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    )
    if naive == "reject" and result.tzinfo is None:
        raise ValueError("aware_time_required")
    return result


def aware_instant(value):
    """``instant`` that rejects times without a time zone (sync alerts, weigh-ins)."""
    return instant(value, naive="reject")


def kind(workout):
    text = workout["workout_type"].lower()
    if text in ("running", "run"):
        return "run"
    if "strength" in text or text == "traditional strength training":
        return "lift"
    return None


def overlaps(a, b):
    if a["kind"] != b["kind"]:
        return False
    start = max(instant(a["start_time"]), instant(b["start_time"]))
    end = min(instant(a["end_time"]), instant(b["end_time"]))
    shorter = min(
        (instant(x["end_time"]) - instant(x["start_time"])).total_seconds()
        for x in (a, b)
    )
    return shorter > 0 and (end - start).total_seconds() / shorter >= 0.7


def zone_at(approval, moment, default="America/Los_Angeles"):
    """Use the explicit published location on the day; never the runner's TZ."""
    schedule = (
        approval.get("implementation_state", {})
        .get("publication_receipt", {})
        .get("schedule", [])
    )
    matches = []
    for row in schedule:
        zone = ZoneInfo(row["zone"])
        local = moment.astimezone(zone)
        if str(local.date()) == row["date"]:
            matches.append(
                (
                    local.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(
                        UTC
                    ),
                    row["zone"],
                )
            )
    # Date-line travel can match two local dates. The later local day boundary
    # takes precedence over the previous origin day rather than list order.
    return max(matches)[1] if matches else default


def approved(state):
    result = state.get("approved_coaching_weeks", {}).get(
        state.get("current_approved_coaching_week"), {}
    )
    return result if result.get("status") == "approved" else {}


# Most trusted first: the athlete's own Watch rating, Apple's estimate, then their Discord reply.
EFFORT_SOURCES = ("watch_rating", "apple_estimate", "athlete_reply")


def workout_effort(session):
    """A check-in session's effort and its source, keeping every value seen.

    Apple's scores live in session["effort_scores"]; the athlete's replies stay in
    the session's feedback. A reply never replaces Apple's score: both are returned,
    and "value" follows EFFORT_SOURCES. None when there is no effort at all.
    """
    scores = session.get("effort_scores") or {}
    replies = [
        f["effort_0_10"]
        for f in session.get("feedback") or ()
        if f.get("effort_0_10") is not None
    ]
    values = {
        "watch_rating": scores.get("watch_rating"),
        "apple_estimate": scores.get("apple_estimate"),
        "athlete_reply": replies[-1] if replies else None,
    }
    source = next((k for k in EFFORT_SOURCES if values[k] is not None), None)
    if source is None:
        return None
    return {"value": values[source], "source": source, **values}
