"""Recovery numbers per local day, each beside the athlete's own recent baseline.

Read-only facts for `trainer.py recovery`: resting HR, HRV, sleep, wrist
temperature, sleeping breathing rate and SpO2 from `daily_metrics`. Each value
comes with the median of the same metric over the days before it and the
difference from that median. There is no readiness score and no illness verdict:
the numbers are review prompts. Missing values are null, never zero.
"""

from datetime import date, datetime, timedelta
import statistics
from zoneinfo import ZoneInfo

CALCULATION_VERSION = 1
BASELINE_DAYS = 28  # the baseline for a day is the 28 local days before it
MIN_BASELINE_DAYS = 14  # fewer recorded days in that window: baseline unknown

# Output name -> daily_metrics column. All are numbers where zero or less means
# "not recorded" (a resting HR, HRV, temperature or SpO2 of 0 isn't a reading).
NUMERIC = {
    "resting_hr_bpm": "resting_hr_bpm",
    "hrv_sdnn_ms": "hrv_sdnn_ms",
    "sleep_hours": "sleep_hours",
    "sleep_deep_hours": "sleep_deep_hours",
    "sleep_rem_hours": "sleep_rem_hours",
    "wrist_temp_f": "wrist_temp_f",
    "sleeping_resp_rate_bpm": "sleeping_resp_rate_bpm",
    "oxygen_saturation_pct": "oxygen_saturation_pct",
}
CLOCK = {"sleep_start": "sleep_start_time", "sleep_end": "sleep_end_time"}
COLUMNS = ("date", *NUMERIC.values(), *CLOCK.values())

UNITS = {
    "resting_hr_bpm": "beats per minute",
    "hrv_sdnn_ms": "milliseconds (SDNN)",
    "sleep_hours": "hours asleep (core + deep + REM)",
    "sleep_deep_hours": "hours",
    "sleep_rem_hours": "hours",
    "wrist_temp_f": "degrees Fahrenheit (absolute sleeping wrist temperature)",
    "sleeping_resp_rate_bpm": "breaths per minute",
    "oxygen_saturation_pct": "percent",
    "sleep_start": (
        "local time; minutes_from_midnight counts from midnight at the start of "
        "the wake-up day, so 23:30 the evening before is -30"
    ),
    "sleep_end": "local time; minutes_from_midnight as for sleep_start",
    "difference": "value minus baseline median, in the metric's unit (minutes for times)",
}

LIMITATIONS = [
    "Sleep belongs to the day it ends on (the wake-up day); a sleep ending at "
    "18:00 or later counts toward the next day. Naps on that day are included.",
    "sleep_start and sleep_end are the earliest and latest sleep or in-bed "
    "records of that day, so time in bed before falling asleep and naps can "
    "move them.",
    "Sleep times use the athlete's home time zone, including during travel.",
    "A night with no staged sleep (total 0) has unknown sleep totals; a night "
    "with neither deep nor REM recorded has unknown deep and REM (older or "
    "iPhone-only nights are not staged).",
    "Today is partial: resting HR, HRV, breathing rate and SpO2 can still change "
    "as the day goes on.",
    "Baselines are medians of the athlete's own recorded days; a missing day is "
    "skipped, never counted as zero. A recent illness inside the baseline "
    "window moves the median only if it covers many of those days.",
]
INTERPRETATION = (
    "Review prompts for the coach and the athlete, not a readiness score or illness "
    "verdict: no number here decides training. A null value or baseline is "
    "missing data, not a normal reading."
)


def _day(value):
    return value if isinstance(value, date) else date.fromisoformat(str(value))


def _number(value):
    if value is None:
        return None
    value = float(value)
    return value if value > 0 else None


def _instant(value):
    """A timestamptz as an aware datetime; None if absent or without a zone."""
    if value is None:
        return None
    if isinstance(value, str):
        value = datetime.fromisoformat(value.replace("Z", "+00:00"))
    # timestamptz never arrives naive; refuse to guess a zone for one that does.
    return value if value.tzinfo is not None else None


def readings(row, tz):
    """One stored row as {metric: value}, with unknowns as None."""
    day = _day(row["date"])
    out = {name: _number(row.get(column)) for name, column in NUMERIC.items()}
    deep, rem = row.get("sleep_deep_hours"), row.get("sleep_rem_hours")
    if out["sleep_hours"] is None or not (float(deep or 0) or float(rem or 0)):
        # No staged sleep, or a night without stages: stage totals of 0 are not
        # measurements.
        out["sleep_deep_hours"] = out["sleep_rem_hours"] = None
    else:
        # A staged night can genuinely have 0 of one stage; keep that zero.
        out["sleep_deep_hours"] = None if deep is None else float(deep)
        out["sleep_rem_hours"] = None if rem is None else float(rem)
    for name, column in CLOCK.items():
        moment = _instant(row.get(column))
        local = None if moment is None else moment.astimezone(tz)
        out[name] = (
            None
            if local is None
            else {
                "local_time": local.replace(microsecond=0).isoformat(),
                "minutes_from_midnight": round(
                    (local.date() - day).days * 1440
                    + local.hour * 60
                    + local.minute
                    + local.second / 60
                ),
            }
        )
    return out


def _scalar(name, value):
    if value is None:
        return None
    return value["minutes_from_midnight"] if name in CLOCK else value


def baseline(by_day, day, name):
    """Median of `name` over the BASELINE_DAYS days before `day`."""
    start = day - timedelta(days=BASELINE_DAYS)
    values = [
        v
        for d in (start + timedelta(days=i) for i in range(BASELINE_DAYS))
        if d in by_day and (v := _scalar(name, by_day[d][name])) is not None
    ]
    enough = len(values) >= MIN_BASELINE_DAYS
    median = statistics.median(values) if enough else None
    if median is not None:
        median = round(median) if name in CLOCK else round(median, 2)
    return {
        "median": median,
        "recorded_days": len(values),
        "status": "ok" if enough else "insufficient_data",
    }


def recovery_days(rows, today, days, zone):
    """Pure calculation: per-day values, baselines and differences, newest last."""
    tz = ZoneInfo(zone)
    by_day = {_day(r["date"]): readings(r, tz) for r in rows}
    first = today - timedelta(days=days - 1)
    result = []
    for offset in range(days):
        day = first + timedelta(days=offset)
        values = by_day.get(day)
        metrics = {}
        for name in (*NUMERIC, *CLOCK):
            value = values[name] if values else None
            base = baseline(by_day, day, name)
            current = _scalar(name, value)
            diff = (
                None
                if current is None or base["median"] is None
                else (
                    round(current - base["median"])
                    if name in CLOCK
                    else round(current - base["median"], 2)
                )
            )
            metrics[name] = {"value": value, "baseline": base, "difference": diff}
        result.append(
            {
                "date": str(day),
                "partial": day == today,
                "recorded": values is not None,
                "evidence_ref": f"metric:recovery:{day}" if values else None,
                "baseline_window": {
                    "start": str(day - timedelta(days=BASELINE_DAYS)),
                    "end_inclusive": str(day - timedelta(days=1)),
                },
                "metrics": metrics,
            }
        )
    return result, by_day


def coverage(day_rows):
    names = (*NUMERIC, *CLOCK)
    return {
        "expected_days": len(day_rows),
        "days_with_any_record": sum(d["recorded"] for d in day_rows),
        "missing_dates": [d["date"] for d in day_rows if not d["recorded"]],
        "recorded_days_by_metric": {
            n: sum(d["metrics"][n]["value"] is not None for d in day_rows)
            for n in names
        },
        "insufficient_baseline_days_by_metric": {
            n: sum(
                d["metrics"][n]["baseline"]["status"] == "insufficient_data"
                for d in day_rows
            )
            for n in names
        },
    }


def recovery_query(c, athlete, today, days, zone):
    """Read-only facts for `trainer.py recovery`. Returns (data, refs, tables, window)."""
    first = today - timedelta(days=days - 1)
    lookback = first - timedelta(days=BASELINE_DAYS)
    c.execute(
        f"""SELECT {",".join(COLUMNS)} FROM daily_metrics WHERE athlete_id=%s
        AND date>=%s AND date<=%s ORDER BY date""",
        (athlete, lookback, today),
    )
    rows = [dict(r) for r in c.fetchall()]
    day_rows, by_day = recovery_days(rows, today, days, zone)
    data = {
        "days": day_rows,
        "coverage": coverage(day_rows),
        "calculation_version": CALCULATION_VERSION,
        "baseline": {
            "statistic": "median",
            "window_days": BASELINE_DAYS,
            "window": "the local days before each day, not including it",
            "min_recorded_days": MIN_BASELINE_DAYS,
        },
        "units": UNITS,
        "limitations": LIMITATIONS,
        "interpretation": INTERPRETATION,
    }
    # Every stored day read, including look-back days that feed the baselines.
    refs = [f"metric:recovery:{d}" for d in sorted(by_day)]
    window = {
        "start": str(first),
        "end_inclusive": str(today),
        "includes_partial_today": True,
        "baseline_lookback_start": str(lookback),
    }
    return data, refs, ["daily_metrics"], window
