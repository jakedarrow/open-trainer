"""Approved runs as Garmin workout files, for the OpenTrainer Connect IQ watch app.

The watch lists upcoming runs, then downloads one as a FIT workout that Garmin's own
Run activity plays step by step. Runs come from the same validated, approved document
as Apple Watch delivery (``running_workout_delivery``).

FIT format: https://developer.garmin.com/fit/protocol/
"""

from datetime import datetime, timezone
import hashlib
import hmac
import struct
from uuid import UUID
from zoneinfo import ZoneInfo

from trainer.running_workout_delivery import read_running_workouts

METERS_PER_MILE = 1609.344
# Garmin alerts on a range, so a single pace or power target becomes a band around it.
PACE_BAND_SECONDS = 15
POWER_BAND = 0.05

FIT_EPOCH = int(datetime(1989, 12, 31, tzinfo=timezone.utc).timestamp())
MAX_NAME_BYTES = 30
MAX_STEP_NAME_BYTES = 15  # the longest every supported watch shows

# FIT base types: (type id, struct format)
ENUM, UINT16, UINT32, UINT32Z = (0x00, "B"), (0x84, "H"), (0x86, "I"), (0x8C, "I")
STRING = 0x07
FILE_ID, WORKOUT, WORKOUT_STEP = 0, 26, 27
WARMUP, ACTIVE, REST, COOLDOWN = 2, 0, 1, 3
TIME, DISTANCE, REPEAT = 0, 1, 6
SPEED, HEART_RATE, OPEN, POWER = 0, 1, 2, 4


def watch_token(token_hash):
    """The watch's own credential: it can read runs and nothing else.

    Derived from the SHA-256 of the phone's token, so a phone can work it out for its
    watch, nothing new is stored, and replacing the phone's token replaces it too.
    """
    return hmac.new(
        bytes.fromhex(token_hash), b"open-trainer/garmin-watch/v1", hashlib.sha256
    ).hexdigest()


def _crc(data):
    crc = 0
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = (crc >> 1) ^ 0xA001 if crc & 1 else crc >> 1
    return crc


def _text(value, limit):
    """UTF-8 cut to ``limit`` bytes without splitting a character, null-terminated."""
    cut = " ".join(value.split()).encode()[:limit].decode(errors="ignore").rstrip()
    return cut.encode() + b"\0"


def _message(number, fields):
    """A FIT definition and its one data record. Fields: (number, type, value)."""
    definition = struct.pack("<BBBHB", 0x40, 0, 0, number, len(fields))
    record = b"\0"
    for field, kind, value in fields:
        if kind == STRING:
            data, base = value, STRING
        else:
            base, code = kind
            data = struct.pack("<" + code, value)
        definition += struct.pack("BBB", field, len(data), base)
        record += data
    return definition + record


def _speed(seconds_per_mile):
    return round(METERS_PER_MILE / seconds_per_mile * 1000)  # mm/s


def _pace_band(seconds_per_mile):
    return (
        SPEED,
        0,
        _speed(seconds_per_mile + PACE_BAND_SECONDS),
        _speed(seconds_per_mile - PACE_BAND_SECONDS),
    )


def _target(alert):
    """(target type, zone, low, high), or None when the watch can't alert on it."""
    kind = alert["type"] if alert else None
    if kind == "pace_range":
        slowest = _speed(alert["slowest_seconds_per_mile"])
        return SPEED, 0, slowest, _speed(alert["fastest_seconds_per_mile"])
    if kind == "pace_threshold":
        return _pace_band(alert["seconds_per_mile"])
    if kind == "heart_rate_zone":
        return HEART_RATE, alert["zone"], 0, 0
    if kind == "heart_rate_range":  # FIT stores bpm + 100, below that is % of max
        return HEART_RATE, 0, alert["min_bpm"] + 100, alert["max_bpm"] + 100
    if kind in ("power_range", "power_threshold"):  # FIT stores watts + 1000
        low = alert.get("min_watts") or round(alert["watts"] * (1 - POWER_BAND))
        high = alert.get("max_watts") or round(alert["watts"] * (1 + POWER_BAND))
        return POWER, 0, low + 1000, high + 1000
    return None


def _step_name(label, alert):
    """Cadence is shown in the name: Garmin watches disagree on its units as a target."""
    kind = alert["type"] if alert else None
    if kind == "cadence_range":
        return f"{label} {alert['min_spm']}-{alert['max_spm']}spm"
    if kind == "cadence_threshold":
        return f"{label} {alert['spm']}spm"
    return label


def _steps(run):
    """(name, duration type, duration, intensity, target) in order, repeats last."""
    if run.get("pacer"):
        meters, seconds = (
            run["pacer"]["distance_meters"],
            run["pacer"]["target_seconds"],
        )
        # Paces outside the range a coach can set directly get no alert.
        pace = seconds / (meters / METERS_PER_MILE)
        target = _pace_band(pace) if 240 <= pace <= 1800 else None
        return [("Run", DISTANCE, round(meters * 100), ACTIVE, target)]

    steps = []

    def timed(label, seconds, intensity, alert):
        name = _step_name(label, alert)
        steps.append((name, TIME, seconds * 1000, intensity, _target(alert)))

    if run["warmup_seconds"]:
        timed("Warm up", run["warmup_seconds"], WARMUP, run.get("warmup_alert"))
    for interval in run["intervals"]:
        first = len(steps)
        limit = interval.get("work_pace_limit")
        alert = interval.get("work_alert") or (
            {"type": "pace_range", **limit} if limit else None
        )
        timed("Run", interval["work_seconds"], ACTIVE, alert)
        if interval["recovery_seconds"]:
            recovery = interval["recovery_seconds"]
            timed("Recover", recovery, REST, interval.get("recovery_alert"))
        if interval["repetitions"] > 1:
            steps.append((None, REPEAT, first, None, interval["repetitions"]))
    if run["cooldown_seconds"]:
        timed("Cool down", run["cooldown_seconds"], COOLDOWN, run.get("cooldown_alert"))
    return steps


def _local(run):
    moment = datetime.fromisoformat(run["scheduled_at"])
    return moment.astimezone(ZoneInfo(run["timezone"]))


def _name(run):
    """Dated, because the watch keeps every download in one list of workouts."""
    return f"{_local(run):%b} {_local(run).day} {run['title']}"


def fit_workout(run):
    """One approved run as the bytes of a FIT workout file, the same every time."""
    steps = _steps(run)
    created = int(datetime.fromisoformat(run["scheduled_at"]).timestamp()) - FIT_EPOCH
    serial = UUID(run["id"]).int & 0xFFFFFFFF or 1
    body = _message(
        FILE_ID,
        [
            (0, ENUM, 5),  # workout
            (1, UINT16, 255),  # manufacturer: development
            (2, UINT16, 0),
            (3, UINT32Z, serial),
            (4, UINT32, created),
        ],
    )
    body += _message(
        WORKOUT,
        [
            (4, ENUM, 1),  # running
            (11, ENUM, 1 if run.get("location") == "indoor" else 0),  # treadmill
            (6, UINT16, len(steps)),
            (8, STRING, _text(_name(run), MAX_NAME_BYTES)),
        ],
    )
    for index, (name, duration_type, duration, intensity, target) in enumerate(steps):
        fields = [
            (254, UINT16, index),
            (1, ENUM, duration_type),
            (2, UINT32, duration),
        ]
        if duration_type == REPEAT:
            fields += [(3, ENUM, OPEN), (4, UINT32, target)]
        else:
            kind, zone, low, high = target or (OPEN, 0, 0, 0)
            fields += [
                (0, STRING, _text(name, MAX_STEP_NAME_BYTES)),
                (7, ENUM, intensity),
                (3, ENUM, kind),
                (4, UINT32, zone),
                (5, UINT32, low),
                (6, UINT32, high),
            ]
        body += _message(WORKOUT_STEP, fields)
    header = struct.pack("<BBHI4s", 14, 0x10, 2100, len(body), b".FIT")
    header += struct.pack("<H", _crc(header))
    return header + body + struct.pack("<H", _crc(header + body))


def _minutes(run):
    if run.get("pacer"):
        seconds = run["pacer"]["target_seconds"]
    else:
        seconds = run["warmup_seconds"] + run["cooldown_seconds"]
        for item in run["intervals"]:
            each = item["work_seconds"] + item["recovery_seconds"]
            seconds += each * item["repetitions"]
    return max(1, round(seconds / 60))


def _upcoming(db, athlete, now):
    now = now or datetime.now(timezone.utc)
    runs = read_running_workouts(db, athlete)["workouts"]
    return sorted(
        (
            run
            for run in runs
            if _local(run).date() >= now.astimezone(ZoneInfo(run["timezone"])).date()
        ),
        key=_local,
    )


def read_garmin_workouts(db, athlete, now=None):
    """Today's and later approved runs, kept short because old watches have little memory.

    ``rev`` changes whenever the file does, so the watch knows its saved copy is old.
    """
    return {
        "version": 1,
        "workouts": [
            {
                "id": run["id"],
                "rev": hashlib.sha256(fit_workout(run)).hexdigest()[:8],
                "title": run["title"][:40],
                "date": str(_local(run).date()),
                "day": f"{_local(run):%a %b} {_local(run).day}",
                "minutes": _minutes(run),
            }
            for run in _upcoming(db, athlete, now)
        ],
    }


def read_garmin_workout_file(db, athlete, workout_id, now=None):
    """The FIT file for one upcoming approved run, or None if there isn't one."""
    for run in _upcoming(db, athlete, now):
        if run["id"].lower() == workout_id:
            return fit_workout(run)
    return None
