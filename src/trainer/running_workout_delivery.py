"""Read validated, explicitly approved running prescriptions for the phone app."""

from datetime import date, datetime, timedelta
from uuid import UUID
from zoneinfo import ZoneInfo
from trainer import state_store


class RunningPlanError(ValueError):
    pass


PACE_KEYS = ("fastest_seconds_per_mile", "slowest_seconds_per_mile")
MAX_WINDOW_DAYS = 14  # today through the Sunday of next week, at most
MAX_RUNS = 7  # the phone app accepts at most 7 runs per document


def validate_pace_limit(limit):
    """Optional pace alert for jog steps: the Watch alerts outside this range. 4:00-30:00 min/mile."""
    if not isinstance(limit, dict) or set(limit) != set(PACE_KEYS):
        raise ValueError()
    fastest, slowest = (limit[k] for k in PACE_KEYS)
    if (
        any(type(n) is not int for n in (fastest, slowest))
        or not 240 <= fastest < slowest <= 1800
    ):
        raise ValueError()


def public_interval(interval):
    result = {
        k: interval[k] for k in ("work_seconds", "recovery_seconds", "repetitions")
    }
    if "work_pace_limit" in interval:
        result["work_pace_limit"] = {
            k: interval["work_pace_limit"][k] for k in PACE_KEYS
        }
    return result


def validate_document(document, approval):
    try:
        if (
            type(document["version"]) is not int
            or document["version"] != 1
            or document["approval_id"] != approval["approval_id"]
        ):
            raise ValueError()
        # The Watch window is the approved program's own dates: from the day it was planned through
        # the end of the week it plans for (normally the next Sunday). At most two weeks, so a plan
        # made early in a week can still cover the following Monday-Sunday week.
        start, end = (
            date.fromisoformat(document["week_start"]),
            date.fromisoformat(document["week_end"]),
        )
        if (
            str(start) != approval["plan"]["target_start"]
            or str(end) != approval["plan"]["target_end"]
        ):
            raise ValueError()
        if not start <= end <= start + timedelta(days=MAX_WINDOW_DAYS - 1):
            raise ValueError()
        rows = document["workouts"]
        if not isinstance(rows, list) or not 1 <= len(rows) <= MAX_RUNS:
            raise ValueError()
        ids, days = set(), set()
        for row in rows:
            identity = str(UUID(row["id"]))
            moment = datetime.fromisoformat(row["scheduled_at"])
            local = moment.astimezone(ZoneInfo(row["timezone"]))
            if moment.tzinfo is None or not start <= local.date() <= end:
                raise ValueError()
            if identity in ids or local.date() in days:
                raise ValueError()
            ids.add(identity)
            days.add(local.date())
            for key in ("title", "instructions", "condition"):
                if not isinstance(row[key], str) or not 1 <= len(row[key]) <= 4000:
                    raise ValueError()
            values = [row["warmup_seconds"], row["cooldown_seconds"]]
            if (
                not isinstance(row["intervals"], list)
                or not 1 <= len(row["intervals"]) <= 10
            ):
                raise ValueError()
            total = sum(values)
            last = len(row["intervals"]) - 1
            for index, interval in enumerate(row["intervals"]):
                work, recovery, reps = (
                    interval[k]
                    for k in ("work_seconds", "recovery_seconds", "repetitions")
                )
                if (
                    any(type(n) is not int or n <= 0 for n in (work, reps))
                    or type(recovery) is not int
                    or reps > 100
                ):
                    raise ValueError()
                # A zero recovery is only allowed for one final jog, which then runs straight into the cool-down walk.
                if recovery < 0 or (recovery == 0 and (index != last or reps != 1)):
                    raise ValueError()
                total += (work + recovery) * reps
                values.extend((work, recovery) if recovery else (work,))
                if "work_pace_limit" in interval:
                    validate_pace_limit(interval["work_pace_limit"])
            if (
                any(type(n) is not int or not 0 < n <= 3600 for n in values)
                or total > 14400
            ):
                raise ValueError()
        # Only the public contract is returned; never include the raw coaching state.
        result = {
            k: document[k] for k in ("version", "approval_id", "week_start", "week_end")
        }
        result["workouts"] = [
            {
                **{
                    k: row[k]
                    for k in (
                        "id",
                        "title",
                        "scheduled_at",
                        "timezone",
                        "warmup_seconds",
                        "cooldown_seconds",
                        "instructions",
                        "condition",
                    )
                },
                "intervals": [
                    public_interval(interval) for interval in row["intervals"]
                ],
            }
            for row in rows
        ]
        return result
    except (KeyError, TypeError, ValueError, AttributeError):
        raise RunningPlanError("invalid_approved_running_plan") from None


def read_running_workouts(db, athlete):
    with db.get_cursor() as cur:
        approval = state_store.approved_week(cur, athlete)
    if not approval or approval.get("status") != "approved":
        return {
            "version": 1,
            "approval_id": None,
            "week_start": None,
            "week_end": None,
            "workouts": [],
        }
    document = approval.get("implementation_state", {}).get("watch_running_workouts")
    if not document:
        return {
            "version": 1,
            "approval_id": approval["approval_id"],
            "week_start": approval["plan"]["target_start"],
            "week_end": approval["plan"]["target_end"],
            "workouts": [],
        }
    return validate_document(document, approval)
