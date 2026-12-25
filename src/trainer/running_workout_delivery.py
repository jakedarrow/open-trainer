"""Read validated, explicitly approved running prescriptions for the phone app.

Supports all Apple Watch WorkoutKit running alerts (pace range/threshold with
current or average metric, heart rate zone/range, outdoor running power
range/threshold, outdoor cadence range/threshold), warmup/recovery/cooldown step
alerts, outdoor/indoor location, and Apple Watch Pacer workouts, while keeping
100% backwards compatibility with ``work_pace_limit``.
"""

from datetime import date, datetime, timedelta
from uuid import UUID
from zoneinfo import ZoneInfo

from trainer import state_store


class RunningPlanError(ValueError):
    pass


PACE_KEYS = ("fastest_seconds_per_mile", "slowest_seconds_per_mile")
ALERT_METRICS = ("current", "average")
LOCATIONS = ("outdoor", "indoor")
OUTDOOR_ONLY_ALERT_TYPES = frozenset(
    ("power_range", "power_threshold", "cadence_range", "cadence_threshold")
)
MAX_WINDOW_DAYS = 14  # today through the Sunday of next week, at most
MAX_RUNS = 7  # the phone app accepts at most 7 runs per document


def validate_pace_limit(limit):
    """Legacy pace alert for jog steps: the Watch alerts outside this range. 4:00-30:00 min/mile."""
    if not isinstance(limit, dict) or set(limit) != set(PACE_KEYS):
        raise ValueError()
    fastest, slowest = (limit[k] for k in PACE_KEYS)
    if (
        any(type(n) is not int for n in (fastest, slowest))
        or not 240 <= fastest < slowest <= 1800
    ):
        raise ValueError()


def _validate_metric(alert):
    metric = alert.get("metric", "current")
    if metric not in ALERT_METRICS:
        raise ValueError()
    return metric


def validate_alert(alert, location="outdoor"):
    """Validate and normalize any Apple Watch WorkoutKit running alert."""
    if not isinstance(alert, dict) or "type" not in alert:
        raise ValueError()
    kind = alert["type"]
    if location == "indoor" and kind in OUTDOOR_ONLY_ALERT_TYPES:
        raise ValueError()

    if kind == "pace_range":
        allowed = {"type", *PACE_KEYS, "metric"}
        if not set(alert) <= allowed or not set(PACE_KEYS) <= set(alert):
            raise ValueError()
        fastest, slowest = (
            alert["fastest_seconds_per_mile"],
            alert["slowest_seconds_per_mile"],
        )
        if (
            any(type(n) is not int for n in (fastest, slowest))
            or not 240 <= fastest < slowest <= 1800
        ):
            raise ValueError()
        return {
            "type": "pace_range",
            "fastest_seconds_per_mile": fastest,
            "slowest_seconds_per_mile": slowest,
            "metric": _validate_metric(alert),
        }

    if kind == "pace_threshold":
        allowed = {"type", "seconds_per_mile", "metric"}
        if not set(alert) <= allowed or "seconds_per_mile" not in alert:
            raise ValueError()
        sec = alert["seconds_per_mile"]
        if type(sec) is not int or not 240 <= sec <= 1800:
            raise ValueError()
        return {
            "type": "pace_threshold",
            "seconds_per_mile": sec,
            "metric": _validate_metric(alert),
        }

    if kind == "heart_rate_zone":
        if set(alert) != {"type", "zone"}:
            raise ValueError()
        zone = alert["zone"]
        if type(zone) is not int or not 1 <= zone <= 5:
            raise ValueError()
        return {"type": "heart_rate_zone", "zone": zone}

    if kind == "heart_rate_range":
        if set(alert) != {"type", "min_bpm", "max_bpm"}:
            raise ValueError()
        lo, hi = alert["min_bpm"], alert["max_bpm"]
        if any(type(n) is not int for n in (lo, hi)) or not 40 <= lo < hi <= 240:
            raise ValueError()
        return {"type": "heart_rate_range", "min_bpm": lo, "max_bpm": hi}

    if kind == "power_range":
        allowed = {"type", "min_watts", "max_watts", "metric"}
        if not set(alert) <= allowed or not {"min_watts", "max_watts"} <= set(alert):
            raise ValueError()
        lo, hi = alert["min_watts"], alert["max_watts"]
        if any(type(n) is not int for n in (lo, hi)) or not 50 <= lo < hi <= 1000:
            raise ValueError()
        return {
            "type": "power_range",
            "min_watts": lo,
            "max_watts": hi,
            "metric": _validate_metric(alert),
        }

    if kind == "power_threshold":
        allowed = {"type", "watts", "metric"}
        if not set(alert) <= allowed or "watts" not in alert:
            raise ValueError()
        watts = alert["watts"]
        if type(watts) is not int or not 50 <= watts <= 1000:
            raise ValueError()
        return {
            "type": "power_threshold",
            "watts": watts,
            "metric": _validate_metric(alert),
        }

    if kind == "cadence_range":
        if set(alert) != {"type", "min_spm", "max_spm"}:
            raise ValueError()
        lo, hi = alert["min_spm"], alert["max_spm"]
        if any(type(n) is not int for n in (lo, hi)) or not 100 <= lo < hi <= 250:
            raise ValueError()
        return {"type": "cadence_range", "min_spm": lo, "max_spm": hi}

    if kind == "cadence_threshold":
        if set(alert) != {"type", "spm"}:
            raise ValueError()
        spm = alert["spm"]
        if type(spm) is not int or not 100 <= spm <= 250:
            raise ValueError()
        return {"type": "cadence_threshold", "spm": spm}

    raise ValueError()


def validate_pacer(pacer):
    """Validate an Apple Watch Pacer workout target (distance + finish time)."""
    if not isinstance(pacer, dict) or set(pacer) != {
        "distance_meters",
        "target_seconds",
    }:
        raise ValueError()
    dist, sec = pacer["distance_meters"], pacer["target_seconds"]
    if (
        isinstance(dist, bool)
        or not isinstance(dist, (int, float))
        or not 100 <= float(dist) <= 100000
    ):
        raise ValueError()
    if type(sec) is not int or not 30 <= sec <= 43200:
        raise ValueError()
    return {"distance_meters": round(float(dist), 2), "target_seconds": sec}


def public_interval(interval, location="outdoor"):
    result = {
        k: interval[k] for k in ("work_seconds", "recovery_seconds", "repetitions")
    }
    if "work_pace_limit" in interval:
        result["work_pace_limit"] = {
            k: interval["work_pace_limit"][k] for k in PACE_KEYS
        }
    if "work_alert" in interval:
        result["work_alert"] = validate_alert(interval["work_alert"], location=location)
    if "recovery_alert" in interval:
        result["recovery_alert"] = validate_alert(
            interval["recovery_alert"], location=location
        )
    return result


def validate_document(document, approval):
    try:
        if (
            type(document["version"]) is not int
            or document["version"] != 1
            or document["approval_id"] != approval["approval_id"]
        ):
            raise ValueError()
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
        public_workouts = []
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

            location = row.get("location", "outdoor")
            if location not in LOCATIONS:
                raise ValueError()

            pacer = None
            if row.get("pacer") is not None:
                pacer = validate_pacer(row["pacer"])
                warmup = row.get("warmup_seconds", 0)
                cooldown = row.get("cooldown_seconds", 0)
                intervals_raw = row.get("intervals", [])
                if (
                    type(warmup) is not int
                    or type(cooldown) is not int
                    or warmup != 0
                    or cooldown != 0
                    or intervals_raw != []
                ):
                    raise ValueError()
                if "warmup_alert" in row or "cooldown_alert" in row:
                    raise ValueError()
                public_row = {
                    k: row[k]
                    for k in (
                        "id",
                        "title",
                        "scheduled_at",
                        "timezone",
                        "instructions",
                        "condition",
                    )
                }
                public_row["warmup_seconds"] = 0
                public_row["cooldown_seconds"] = 0
                public_row["intervals"] = []
                public_row["pacer"] = pacer
                if "location" in row:
                    public_row["location"] = location
                public_workouts.append(public_row)
                continue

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
                if recovery < 0 or (recovery == 0 and (index != last or reps != 1)):
                    raise ValueError()
                total += (work + recovery) * reps
                values.extend((work, recovery) if recovery else (work,))
                if "work_pace_limit" in interval:
                    validate_pace_limit(interval["work_pace_limit"])
                if "work_alert" in interval:
                    validate_alert(interval["work_alert"], location=location)
                if "recovery_alert" in interval:
                    if recovery == 0:
                        raise ValueError()
                    validate_alert(interval["recovery_alert"], location=location)
            if (
                any(type(n) is not int or not 0 < n <= 3600 for n in values)
                or total > 14400
            ):
                raise ValueError()

            public_row = {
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
            }
            if "location" in row:
                public_row["location"] = location
            if "warmup_alert" in row:
                public_row["warmup_alert"] = validate_alert(
                    row["warmup_alert"], location=location
                )
            if "cooldown_alert" in row:
                public_row["cooldown_alert"] = validate_alert(
                    row["cooldown_alert"], location=location
                )
            public_row["intervals"] = [
                public_interval(interval, location=location)
                for interval in row["intervals"]
            ]
            public_workouts.append(public_row)

        result = {
            k: document[k] for k in ("version", "approval_id", "week_start", "week_end")
        }
        result["workouts"] = public_workouts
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
