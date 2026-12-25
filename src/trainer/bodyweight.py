"""Daily Discord weigh-in prompt, strict weight-reply parsing and bodyweight trend.

Nutrition is tracked by the bodyweight trend instead of calorie counting: a rate
fitted over the last 28 days, read against the target only when its 95% range is
clear of it, with the 7-day averages alongside.
This module records self-reported weights and reports the trend; it never changes
the plan, calories or training. Missing days are unknown, never zero or "no change".
"""

import copy
from datetime import date, datetime, time, timedelta, timezone
import os
import re
import statistics
import unicodedata
from zoneinfo import ZoneInfo

from trainer.discord_checkins import APP_SCOPE, STATE_KEY, identity, reconcile_event

# Strict: weigh-in state only holds times this module wrote, plus Discord timestamps.
from trainer.trainer_core import approved, aware_instant as instant, zone_at
from trainer.state_store import StateStore

KEY = "bodyweight_v1"
UTC = timezone.utc
LB_PER_KG = 2.2046226218
CALCULATION_VERSION = 2  # 2: smoothed trend weight and 28-day fitted rate
# Default hypertrophy block target: ~0.8 g/lb protein/day and +0.25 to +0.5 lb/week
# measured from the 28-day fitted rate.
# A saved goal overrides it.
DEFAULT_TARGET = {
    "min_lb_per_week": 0.25,
    "max_lb_per_week": 0.5,
    "source": "default: agreed 2026-11-21 for the current hypertrophy block",
}
MIN_DAYS_PER_AVERAGE = 4  # of 7; fewer recorded days make the average unknown
# Day-to-day swings are ~1.5 lb against a target of a few tenths a week (Dec 13
# review), so the trend is a line fitted over 4 weeks, not one week against the next.
FIT_DAYS = 28
MIN_FIT_WEIGH_INS = 12  # weigh-ins inside the fit window before any verdict
MIN_FIT_SPAN_DAYS = 21  # first to last of them, counting both days
# Smoothed trend weight: each weigh-in moves the trend 10% of the way per day since
# the last one (about a week's memory). Missing days are skipped, never filled.
SMOOTHING_PER_DAY = 0.1
SMOOTHING_LOOKBACK_DAYS = 42  # weigh-ins read before the window to settle the trend
# Two-sided 95% Student t quantiles by degrees of freedom (n - 2 for a line).
_T95 = (
    12.706, 4.303, 3.182, 2.776, 2.571, 2.447, 2.365, 2.306, 2.262, 2.228,
    2.201, 2.179, 2.160, 2.145, 2.131, 2.120, 2.110, 2.101, 2.093, 2.086,
    2.080, 2.074, 2.069, 2.064, 2.060, 2.056, 2.052, 2.048, 2.045, 2.042,
)  # fmt: skip
OUTLIER_FRACTION = 0.03  # ack asks to correct an entry >3% from the previous one
# A mixed message's weight is asked about only within 5% of the last earlier entry,
# so lifting numbers ("Deadlift went well - 315!") don't read as weigh-ins.
MIXED_ASK_FRACTION = 0.05
ACK_TTL = timedelta(hours=12)
OUTBOX_RETENTION = timedelta(days=45)
MAX_SENDS_PER_RUN = 3
LB_RANGE = (80.0, 450.0)
KG_RANGE = (36.0, 205.0)

_UNIT = r"(lbs?|pounds?|#|kgs?|kilos?|kilograms?)"
_NUMBER = r"(\d{2,3}(?:\.\d{1,2})?)"
# The one number in a clear weigh-in, with an optional unit right after it. A sign
# or letter before it ("-185", "x185") or a letter after it ("185x5") rules it out.
_WEIGH_IN_NUMBER = re.compile(
    r"(?<![\w.+\-])" + _NUMBER + r"(?!\d)(?!\.\d)\s*" + _UNIT + r"?(?![a-z])", re.I
)
# Words a weigh-in may carry besides the number: "Weighed in at 198.1lbs this
# morning", "195.5 this morning!", "my weight today is 196". Any other word means
# the message is about something else, so it's not clearly a weigh-in.
_WEIGH_IN_WORDS = frozenset(
    """weighed weigh weighing weight weighin in at this morning am today today's
    i'm im i was is my on the scale says said about around roughly approx
    approximately good gm thanks thx ok okay""".split()
)
# Punctuation a weigh-in may carry; emoji are removed separately.
_WEIGH_IN_PUNCTUATION = set(" \t\n.,!?~:;'\"()*_-")
# Discord custom emoji (<:name:123>) and :shortcode: emoji.
_DISCORD_EMOJI = re.compile(r"<a?:\w+:\d+>|:[a-z0-9_+\-]+:", re.I)
# Where a message with more than one thought splits ("196 and the run felt great").
_SEGMENT_BREAK = re.compile(
    r"[,;\n!?]+|\.(?!\d)|\s[-\u2013\u2014]+\s|\s(?:and|but|plus|also|&|\+)\s", re.I
)
# A reply to the prompt may add a few words ("185.4 lb this morning"), but only one number.
_IN_REPLY = re.compile(
    r"(?<![\d.])" + _NUMBER + r"(?![\d.])\s*" + _UNIT + r"?(?![a-z])", re.I
)
MAX_REPLY_CHARS = 60

# Spelled-out numbers (dictation): "one eighty five point four", "eighty-four".
_UNITS = "zero one two three four five six seven eight nine".split()
_TEENS = (
    "ten eleven twelve thirteen fourteen fifteen sixteen seventeen eighteen nineteen"
).split()
_TENS = "twenty thirty forty fifty sixty seventy eighty ninety".split()
_WORD_VALUES = {
    **{w: i for i, w in enumerate(_UNITS)},
    **{w: 10 + i for i, w in enumerate(_TEENS)},
    **{w: 20 + 10 * i for i, w in enumerate(_TENS)},
}
_NUMBER_WORD = r"(?:" + "|".join(sorted(_WORD_VALUES, key=len, reverse=True)) + r")"
_WORD_RUN = re.compile(
    r"\b(?:a[\s-]+hundred|" + _NUMBER_WORD + r"|hundred)"
    r"(?:[\s-]+(?:" + _NUMBER_WORD + r"|hundred|and|point))*\b",
    re.I,
)


def _below_hundred(words):
    """Value of "eighty five", "twelve" or "seven" (one group), else None."""
    values = [_WORD_VALUES[w] for w in words]
    if len(values) == 1:
        return values[0]
    if len(values) == 2 and values[0] in range(20, 100, 10) and 0 < values[1] < 10:
        return values[0] + values[1]
    return None


def _whole_words(words):
    """Digits for the whole-number part, or None when the words aren't one number.

    Handles "(one|a) hundred (and) eighty five" and the spoken "one eighty five":
    one digit followed by one group from 10 to 99, written side by side. Other
    runs of groups ("eight nine", "five six") are separate numbers, not a weight.
    """
    if not words:
        return None
    if "hundred" in words:
        at = words.index("hundred")
        rest = words[at + 1 :]
        if rest[:1] == ["and"]:
            rest = rest[1:]
        if words[:at] == ["a"]:
            hundreds = 1
        elif len(words[:at]) == 1 and words[0] in _UNITS[1:]:
            hundreds = _WORD_VALUES[words[0]]
        else:
            return None
        if "hundred" in rest or "and" in rest:
            return None
        tail = _below_hundred(rest) if rest else 0
        if tail is None:
            return None
        return str(hundreds * 100 + tail)
    if "and" in words:
        return None
    whole = _below_hundred(words)
    if whole is not None:
        return str(whole)
    lead, rest = words[0], words[1:]
    tail = _below_hundred(rest)
    if lead in _UNITS[1:] and tail is not None and tail >= 10:
        return str(_WORD_VALUES[lead]) + str(tail)
    return None


def _number_from_words(phrase):
    """Digit string for a spelled-out number, or None if it isn't one number."""
    words = re.split(r"[\s-]+", phrase.lower())
    if "point" in words:
        at = words.index("point")
        decimals = words[at + 1 :]
        if not decimals or any(w not in _UNITS for w in decimals):
            return None
        whole = _whole_words(words[:at])
        if whole is None:
            return None
        return whole + "." + "".join(str(_WORD_VALUES[w]) for w in decimals)
    return _whole_words(words)


def _digits_for_words(text):
    """Text with each spelled-out number written in digits, or None.

    None means some number words couldn't be read as one number ("five and six"),
    so the message is too unclear to record.
    """
    failed = False

    def convert(match):
        nonlocal failed
        phrase = match.group(0)
        trimmed = re.sub(r"(?:[\s-]+(?:and|point))+$", "", phrase, flags=re.I)
        number = _number_from_words(trimmed)
        if number is None:
            failed = True
            return phrase
        return number + phrase[len(trimmed) :]

    converted = _WORD_RUN.sub(convert, text)
    return None if failed else converted


def _weight(value, unit):
    unit = (unit or "").lower()
    kg = unit.startswith("k")
    low, high = KG_RANGE if kg else LB_RANGE
    if not low <= value <= high:
        return None
    weight_kg = value if kg else value / LB_PER_KG
    return {
        "weight_kg": round(weight_kg, 3),
        "weight_lb": round(weight_kg * LB_PER_KG, 1),
        "value_entered": value,
        "unit_entered": "kg" if kg else "lb",
        "unit_assumed": not unit,
    }


def _without_emoji(text):
    text = _DISCORD_EMOJI.sub(" ", text)
    return "".join(
        " " if unicodedata.category(ch) in ("So", "Sk", "Mn", "Me", "Cf") else ch
        for ch in text
    )


def _clear_weigh_in(text):
    """Weight dict when ``text`` (numbers already in digits) is clearly a weigh-in.

    Clearly a weigh-in: exactly one number, a plausible body weight with an
    optional unit, and otherwise only weigh-in words, punctuation and emoji. So
    "Weighed in at 198.1lbs this morning" and "196.1lbs today!" count, while
    "5/10", "1 out of 10 today", "185 x 5", "10 reps" and "45 min" never do.
    """
    text = _without_emoji(text).replace("\u2019", "'")
    if len(re.findall(r"\d+(?:\.\d+)?", text)) != 1:
        return None
    match = _WEIGH_IN_NUMBER.search(text)
    if not match:
        return None
    rest = (text[: match.start()] + " " + text[match.end() :]).lower()
    words = re.findall(r"[a-z']+", rest)
    if any(w.strip("'") not in _WEIGH_IN_WORDS for w in words):
        return None
    if any(not ch.isalpha() and ch not in _WEIGH_IN_PUNCTUATION for ch in rest):
        return None
    return _weight(float(match.group(1)), match.group(2))


def parse_weight(text, reply_to_prompt=False):
    """Return a weight dict, or None. Unitless numbers default to pounds.

    Any message that is clearly a weigh-in counts, wherever it was posted:
    one plausible weight plus only weigh-in words ("195.5 this morning!"). Workout
    feedback ("effort 7, knee fine", "did 185 x 5") is never taken. A Reply to the
    weigh-in prompt may also carry a few other words, as long as it has one number.
    Spelled-out numbers ("one eighty five point four") are read as digits first,
    so the same rules apply to them.
    """
    if not isinstance(text, str):
        return None
    short_enough = len(text.strip()) <= MAX_REPLY_CHARS
    text = _digits_for_words(text)
    if text is None:
        return None
    parsed = _clear_weigh_in(text)
    if parsed or not (reply_to_prompt and short_enough):
        return parsed
    if len(re.findall(r"\d+(?:\.\d+)?", text)) != 1:
        return None
    match = _IN_REPLY.search(text)
    return _weight(float(match.group(1)), match.group(2)) if match else None


def is_weight_message(text):
    """True for a message that this module records as a weigh-in wherever it's posted.

    Workout-feedback routing calls this to leave weigh-ins alone, Reply or not.
    """
    return parse_weight(text) is not None


def mixed_weight(text):
    """The weigh-in part of a message that also says something else, or None.

    "196 and the run felt great" splits into "196" and "the run felt great"; exactly
    one part must be clearly a weigh-in. None for a message that is clearly a
    weigh-in as a whole, or that has no such part (or more than one).
    """
    if not isinstance(text, str) or is_weight_message(text):
        return None
    text = _digits_for_words(text)
    if text is None:
        return None
    found = [
        p for p in (_clear_weigh_in(part) for part in _SEGMENT_BREAK.split(text)) if p
    ]
    return found[0] if len(found) == 1 else None


def healthkit_kg(value):
    """Plausible HealthKit body mass in kg from an export cell, else None."""
    try:
        kg = float(value)
    except (TypeError, ValueError):
        return None
    return round(kg, 3) if KG_RANGE[0] <= kg <= KG_RANGE[1] else None


# --- configuration ---------------------------------------------------------


def _clock(value, name):
    try:
        hour, minute = map(int, str(value).strip().split(":"))
        return time(hour, minute)
    except (TypeError, ValueError):
        raise ValueError("invalid_" + name) from None


def config(env=None):
    """Disabled unless ``bodyweight.prompt`` / ``BODYWEIGHT_PROMPT_ENABLED`` is true."""
    if env is None:
        from trainer import settings

        try:
            loaded = settings.load().get("bodyweight", {})
        except settings.SettingsError:
            loaded = {}
        prompt_raw = (
            loaded.get("prompt_time")
            or os.environ.get("BODYWEIGHT_PROMPT_TIME")
            or "07:30"
        )
        deadline_raw = (
            loaded.get("deadline")
            or os.environ.get("BODYWEIGHT_PROMPT_DEADLINE")
            or "10:30"
        )
        if "prompt" in loaded:
            enabled = bool(loaded["prompt"])
        else:
            enabled = (
                os.environ.get("BODYWEIGHT_PROMPT_ENABLED") or ""
            ).strip().lower() == "true"
    else:
        prompt_raw = env.get("BODYWEIGHT_PROMPT_TIME") or "07:30"
        deadline_raw = env.get("BODYWEIGHT_PROMPT_DEADLINE") or "10:30"
        enabled = (env.get("BODYWEIGHT_PROMPT_ENABLED") or "").strip().lower() == "true"
    prompt = _clock(prompt_raw, "bodyweight_prompt_time")
    deadline = _clock(deadline_raw, "bodyweight_prompt_deadline")
    # The prompt is a requested morning window, like the existing next-morning check.
    if not time(4) <= prompt < deadline <= time(12):
        raise ValueError("invalid_bodyweight_prompt_window")
    return {
        "enabled": enabled,
        "prompt_time": prompt,
        "deadline": deadline,
    }


# --- trend math (pure) -----------------------------------------------------


def seven_day_average(by_day, day, min_days=MIN_DAYS_PER_AVERAGE):
    """Mean of recorded days in [day-6, day]. Missing days are skipped, not zero."""
    values = [
        by_day[d] for d in (day - timedelta(days=i) for i in range(7)) if d in by_day
    ]
    return {
        "average_lb": round(statistics.mean(values), 2)
        if len(values) >= min_days
        else None,
        "days_recorded": len(values),
        "window_start": str(day - timedelta(days=6)),
        "window_end": str(day),
    }


def t95(df):
    """Two-sided 95% t quantile; past the table, the Cornish-Fisher approximation."""
    if df <= len(_T95):
        return _T95[df - 1]
    z = 1.959964
    return z + (z**3 + z) / (4 * df)


def smoothed_trend(by_day):
    """Exponentially weighted trend weight on each recorded day, in date order.

    Only weigh-ins update it: after a gap of g days the new weigh-in gets weight
    1 - (1 - SMOOTHING_PER_DAY) ** g, so missing days are skipped, not filled in.
    """
    out = {}
    value = previous = None
    for day in sorted(by_day):
        if value is None:
            value = by_day[day]
        else:
            alpha = 1 - (1 - SMOOTHING_PER_DAY) ** (day - previous).days
            value += alpha * (by_day[day] - value)
        out[day] = round(value, 2)
        previous = day
    return out


def fitted_rate(by_day, today):
    """Least-squares line through the weigh-ins of the last FIT_DAYS days.

    Returns the slope in lb/week with a 95% range (t with n - 2 degrees of
    freedom) and the coverage that decides whether a verdict is allowed.
    """
    start = today - timedelta(days=FIT_DAYS - 1)
    days = sorted(d for d in by_day if start <= d <= today)
    n = len(days)
    span = (days[-1] - days[0]).days + 1 if days else 0
    result = {
        "window_start": str(start),
        "window_end": str(today),
        "weigh_ins": n,
        "first_weigh_in": str(days[0]) if days else None,
        "last_weigh_in": str(days[-1]) if days else None,
        "span_days": span,
        "enough_data": n >= MIN_FIT_WEIGH_INS and span >= MIN_FIT_SPAN_DAYS,
        "lb_per_week": None,
        "range_95_lb_per_week": None,
        "residual_sd_lb": None,
    }
    if n < 3:
        return result
    xs = [(d - today).days for d in days]
    ys = [by_day[d] for d in days]
    mean_x, mean_y = statistics.mean(xs), statistics.mean(ys)
    sxx = sum((x - mean_x) ** 2 for x in xs)
    slope = sum((x - mean_x) * (y - mean_y) for x, y in zip(xs, ys, strict=True)) / sxx
    residuals = [
        y - (mean_y + slope * (x - mean_x)) for x, y in zip(xs, ys, strict=True)
    ]
    # Treats residuals as independent. Multi-day water swings (a rebound after
    # illness) are not, so the range can be too narrow then; the planning skill
    # discounts fits whose window includes an illness.
    sd = (sum(r * r for r in residuals) / (n - 2)) ** 0.5
    margin = t95(n - 2) * sd / sxx**0.5 * 7
    rate = slope * 7
    result.update(
        {
            "lb_per_week": round(rate, 2),
            "range_95_lb_per_week": [round(rate - margin, 2), round(rate + margin, 2)],
            "residual_sd_lb": round(sd, 2),
        }
    )
    return result


def classify(fit, target):
    """A verdict only when the whole 95% range is outside the target."""
    if not fit["enough_data"] or fit["range_95_lb_per_week"] is None:
        return "insufficient_data"
    low, high = fit["range_95_lb_per_week"]
    if high < target["min_lb_per_week"]:
        return "below_target"
    if low > target["max_lb_per_week"]:
        return "above_target"
    return "no_clear_miss"


def trend(by_day, today, days, target=None):
    """by_day maps date -> pounds, including look-back days before the window.

    The verdict comes from the rate fitted over the last FIT_DAYS days; the 7-day
    averages and their week-to-week change are reported alongside, not judged.
    """
    target = target or DEFAULT_TARGET
    by_day = {d: w for d, w in by_day.items() if d <= today}
    smooth = smoothed_trend(by_day)
    start = today - timedelta(days=days - 1)
    daily = []
    for i in range(days):
        day = start + timedelta(days=i)
        average = seven_day_average(by_day, day)
        daily.append(
            {
                "date": str(day),
                "weight_lb": by_day.get(day),
                "trend_weight_lb": smooth.get(day),
                "seven_day_average_lb": average["average_lb"],
                "seven_day_days_recorded": average["days_recorded"],
            }
        )
    current = seven_day_average(by_day, today)
    prior = seven_day_average(by_day, today - timedelta(days=7))
    change = (
        round(current["average_lb"] - prior["average_lb"], 2)
        if current["average_lb"] is not None and prior["average_lb"] is not None
        else None
    )
    fit = fitted_rate(by_day, today)
    latest = max(smooth) if smooth else None
    return {
        "daily": daily,
        "recorded_days": sum(1 for d in daily if d["weight_lb"] is not None),
        "expected_days": days,
        "missing_dates": [d["date"] for d in daily if d["weight_lb"] is None],
        "trend_weight": {
            "weight_lb": smooth[latest] if latest else None,
            "as_of": str(latest) if latest else None,
            "smoothing_per_day": SMOOTHING_PER_DAY,
        },
        "fitted_rate": fit,
        "current_seven_day_average": current,
        "prior_seven_day_average": prior,
        "weekly_change_lb": change,
        "target_lb_per_week": {
            k: target[k] for k in ("min_lb_per_week", "max_lb_per_week")
        },
        "target_source": target.get("source"),
        "trend_vs_target": classify(fit, target),
        "minimum_days_per_average": MIN_DAYS_PER_AVERAGE,
        "minimum_fit_weigh_ins": MIN_FIT_WEIGH_INS,
        "minimum_fit_span_days": MIN_FIT_SPAN_DAYS,
        "interpretation": (
            "Self-reported scale weights; daily values swing about 1.5 lb with water, food "
            "and sodium, so one week against the next can't show a gain of a few tenths. "
            "trend_vs_target comes from a line fitted through the weigh-ins of the last 28 "
            "days: insufficient_data until there are at least 12 spread over at least 21 "
            "days; then below_target or above_target only when the whole 95% range is "
            "outside the target, and no_clear_miss otherwise (which is not proof of being "
            "on target). trend_weight is a smoothed weight that only weigh-ins move. "
            "A 7-day average needs at least 4 recorded days; missing days are unknown, not "
            "zero. weekly_change_lb compares this 7-day average with the one ending 7 days "
            "earlier and is too noisy to judge on its own. "
            "It is a review prompt for nutrition, not an automatic calorie or training change."
        ),
    }


def target_from_goals(goals):
    saved = (goals or {}).get("bodyweight_trend") or {}
    if isinstance(saved.get("min_lb_per_week"), (int, float)) and isinstance(
        saved.get("max_lb_per_week"), (int, float)
    ):
        return {
            "min_lb_per_week": float(saved["min_lb_per_week"]),
            "max_lb_per_week": float(saved["max_lb_per_week"]),
            "source": "goal:bodyweight_trend",
        }
    return dict(DEFAULT_TARGET)


def weight_records(c, athlete, today, first, state):
    """date -> weigh-in record from HealthKit and Discord, first..today inclusive.

    An explicit Discord weigh-in wins; a same-day HealthKit value stays visible
    as `also_recorded`.
    """
    c.execute(
        """SELECT date, weight_kg FROM daily_metrics WHERE athlete_id=%s AND date>=%s AND date<=%s
                 AND weight_kg IS NOT NULL ORDER BY date""",
        (athlete, first, today),
    )
    records = {}
    for row in c.fetchall():
        kg = healthkit_kg(row["weight_kg"])
        if kg is not None:
            day = (
                row["date"]
                if isinstance(row["date"], date)
                else date.fromisoformat(str(row["date"]))
            )
            records[day] = {
                "source": "apple_health",
                "weight_kg": kg,
                "evidence_ref": f"metric:weight:{day}",
            }
    for key, entry in ((state or {}).get("entries") or {}).items():
        day = date.fromisoformat(key)
        if first <= day <= today:
            other = records.get(day)
            # An explicit manual weigh-in (Discord or OpenTrainer app) wins; a same-day HealthKit value stays visible.
            source = entry.get("source") or "discord"
            records[day] = {
                "source": source,
                "weight_kg": entry["weight_kg"],
                "evidence_ref": f"weight:{source}:" + entry["message_id"],
                "recorded_at": entry.get("recorded_at"),
                "value_entered": entry.get("value_entered"),
                "unit_entered": entry.get("unit_entered"),
            }
            if other:
                records[day]["also_recorded"] = {
                    "source": other["source"],
                    "weight_kg": other["weight_kg"],
                    "evidence_ref": other["evidence_ref"],
                }
    return records


def weight_query(c, athlete, today, days, state, goals):
    """Read-only facts for `trainer.py weight`. Returns (data, refs, tables, window)."""
    window_start = today - timedelta(days=days - 1)
    # Room for the earliest 7-day averages and the prior week, the whole fit window
    # however short --days is, and weigh-ins that settle the smoothed trend.
    first = min(
        window_start - timedelta(days=13),
        today - timedelta(days=FIT_DAYS - 1),
        window_start - timedelta(days=SMOOTHING_LOOKBACK_DAYS),
    )
    records = weight_records(c, athlete, today, first, state)
    by_day = {d: round(r["weight_kg"] * LB_PER_KG, 1) for d, r in records.items()}
    target = target_from_goals(goals)
    data = trend(by_day, today, days, target)
    data["entries"] = [
        {"date": str(d), "weight_lb": by_day[d], **records[d]}
        for d in sorted(records)
        if d >= window_start
    ]
    data["calculation_version"] = CALCULATION_VERSION
    data["units"] = {"weight_lb": "pounds", "weight_kg": "kilograms"}
    data["prompt_configured"] = bool(state)
    used = sorted(records)  # including look-back days for the averages, fit and trend
    refs = [records[d]["evidence_ref"] for d in used]
    if target["source"] == "goal:bodyweight_trend":
        refs.append("goal:bodyweight_trend")
    window = {
        "start": str(window_start),
        "end_inclusive": str(today),
        "includes_today": True,
        "lookback_start_for_averages": str(first),
        "fit_window_start": data["fitted_rate"]["window_start"],
    }
    return (
        data,
        refs,
        [
            "bot_state.bodyweight_v1",
            "daily_metrics.weight_kg",
            "bot_state.athlete_goals_v1",
        ],
        window,
    )


# --- Discord prompt and replies --------------------------------------------


def new_state(now, channel_id, user_id, cursor):
    return {
        "version": 1,
        "enabled_at": now.isoformat(),
        "channel_id": str(channel_id),
        "user_id": str(user_id),
        "cursor": str(cursor or "0"),
        "entries": {},
        "outbox": {},
    }


def enqueue(
    state,
    key,
    content,
    now,
    kind,
    reply_to=None,
    proactive=False,
    not_before=None,
    expires_at=None,
):
    """Queue a weigh-in message once per key. Returns True if it was newly queued.

    Uses the shared ``discord_checkins.identity`` nonce, but keeps its own
    ``enqueue`` rather than ``discord_checkins.enqueue`` on purpose:

    - Nonces are ``identity("bodyweight:" + key)``. The prefix keeps weigh-in
      nonces apart from workout-review ones in the same channel, and dropping it
      would change the nonce of any message already queued, so a retry after an
      uncertain send couldn't be matched (``reconcile_event`` looks for the
      nonce in the footer) and could post twice.
    - Entries carry ``kind``, ``created_at``, ``not_before`` and ``expires_at``,
      which the weigh-in sender uses for its send window and outbox retention;
      the shared ``enqueue`` has none of them and doesn't report whether it queued.
    """
    if key in state["outbox"]:
        return False
    state["outbox"][key] = {
        "status": "pending",
        "kind": kind,
        "content": content[:1900],
        "reply_to": reply_to,
        "proactive": proactive,
        "created_at": now.isoformat(),
        "nonce": identity("bodyweight:" + key),
        "not_before": not_before.isoformat() if not_before else None,
        "expires_at": (expires_at or now + ACK_TTL).isoformat(),
    }
    return True


def prompt_window(cfg, zone, now):
    local = now.astimezone(ZoneInfo(zone))
    return (
        datetime.combine(local.date(), cfg["prompt_time"], ZoneInfo(zone)),
        datetime.combine(local.date(), cfg["deadline"], ZoneInfo(zone)),
        str(local.date()),
    )


def schedule_prompt(state, cfg, zone, now):
    """At most one prompt per local day, only inside its window, skipped if already logged."""
    start, end, day = prompt_window(cfg, zone, now)
    queued = state["outbox"].get("prompt:" + day)
    if queued and queued["status"] == "pending" and day in state["entries"]:
        queued["status"] = "expired"  # already logged before the prompt went out
    if not start <= now < end or day in state["entries"]:
        return False
    return enqueue(
        state,
        "prompt:" + day,
        "Morning weigh-in? Reply to this message with your weight (e.g. 185.4 or 185.4 lb). "
        "Skipping is fine: missing days are left out of the 7-day average, not counted as zero.",
        now,
        "prompt",
        proactive=True,
        not_before=start,
        expires_at=end,
    )


def _fmt_day(day):
    return date.fromisoformat(day).strftime("%a %b %-d")


def record(state, msg, parsed, now, zone):
    stamp = instant(msg.get("timestamp") or now)
    day = str(stamp.astimezone(ZoneInfo(zone)).date())
    previous = state["entries"].get(day)
    entry = {
        **{
            k: parsed[k]
            for k in (
                "weight_kg",
                "weight_lb",
                "value_entered",
                "unit_entered",
                "unit_assumed",
            )
        },
        "source": "discord",
        "message_id": str(msg["id"]),
        "recorded_at": stamp.isoformat(),
        "local_date": day,
        "timezone": zone,
    }
    if previous:
        entry["replaced"] = (
            [{k: previous[k] for k in ("weight_lb", "message_id", "recorded_at")}]
            + previous.get("replaced", [])
        )[:5]
    state["entries"][day] = entry
    return day, previous


def ack_text(state, day, previous):
    entry = state["entries"][day]
    line = f"Logged {entry['weight_lb']:g} lb for {_fmt_day(day)}."
    if entry["unit_entered"] == "kg":
        line = f"Logged {entry['value_entered']:g} kg ({entry['weight_lb']:g} lb) for {_fmt_day(day)}."
    if previous:
        line += (
            f" It replaces the earlier {previous['weight_lb']:g} lb entry for that day."
        )
    earlier = [d for d in state["entries"] if d < day]
    if earlier:
        last = state["entries"][max(earlier)]
        if (
            abs(entry["weight_lb"] - last["weight_lb"])
            > OUTLIER_FRACTION * last["weight_lb"]
        ):
            line += (
                f" That's {entry['weight_lb'] - last['weight_lb']:+.1f} lb from {_fmt_day(max(earlier))};"
                " send the corrected number if it was a typo."
            )
    by_day = {
        date.fromisoformat(d): e["weight_lb"] for d, e in state["entries"].items()
    }
    average = seven_day_average(by_day, date.fromisoformat(day))
    if average["average_lb"] is not None:
        line += f" 7-day average: {average['average_lb']:.1f} lb ({average['days_recorded']} of 7 days)."
    else:
        line += f" {average['days_recorded']} of 7 days logged; the 7-day average needs {MIN_DAYS_PER_AVERAGE}."
    return line


def _same_as_logged(state, day, parsed):
    """True when ``day`` already has this weight and its confirmation wasn't dropped."""
    entry = state["entries"].get(day)
    if not entry or entry["weight_lb"] != parsed["weight_lb"]:
        return False
    ack = state["outbox"].get("ack:" + entry["message_id"])
    return not ack or ack["status"] != "expired"


def _near_last_weight(state, day, parsed):
    """True when ``parsed`` is within MIXED_ASK_FRACTION of the last entry before ``day``."""
    earlier = [d for d in state["entries"] if d < day]
    if not earlier:
        return True
    last = state["entries"][max(earlier)]["weight_lb"]
    return abs(parsed["weight_lb"] - last) <= MIXED_ASK_FRACTION * last


def _local_day(msg, now, zone_for):
    stamp = instant(msg.get("timestamp") or now)
    return str(stamp.astimezone(ZoneInfo(zone_for(stamp))).date())


def confirm_text(parsed, day):
    value = f"{parsed['value_entered']:g}"
    return (
        f"Was {value} {parsed['unit_entered']} your weigh-in for {_fmt_day(day)}? "
        "I didn't log it because the message had other things in it. "
        f"Send the number on its own (e.g. {value}) and I'll log it."
    )


def consume(state, messages, now, zone_for):
    """Record weigh-ins wherever the athlete posts them.

    A message that is clearly a weigh-in is recorded whether it's plain or a Reply
    to anything. A Reply to the weigh-in prompt may carry a few other words. A
    message that mixes a weight with other things is not recorded; the athlete is asked
    to send the number on its own, and the rest goes to workout routing as usual.
    """
    prompts = {
        e["message_id"]
        for k, e in state["outbox"].items()
        if k.startswith("prompt:") and e.get("message_id")
    }
    recorded = 0
    for msg in sorted(messages, key=lambda m: int(m["id"])):
        author = msg.get("author", {})
        text = msg.get("content") or ""
        if (
            author.get("bot")
            or str(author.get("id")) != state["user_id"]
            or not text.strip()
        ):
            continue
        parent = str((msg.get("message_reference") or {}).get("message_id") or "")
        to_prompt = bool(parent) and parent in prompts
        parsed = parse_weight(text, reply_to_prompt=to_prompt)
        mid = str(msg["id"])
        if not parsed:
            mixed = mixed_weight(text)
            if mixed:
                day = _local_day(msg, now, zone_for)
                if not _same_as_logged(state, day, mixed) and _near_last_weight(
                    state, day, mixed
                ):
                    enqueue(
                        state,
                        "ack:" + mid,
                        confirm_text(mixed, day),
                        now,
                        "ack",
                        reply_to=mid,
                    )
            elif to_prompt:
                enqueue(
                    state,
                    "ack:" + mid,
                    "I couldn't read a weight from that. Reply with just the number, "
                    "e.g. 185.4 or 84 kg.",
                    now,
                    "ack",
                    reply_to=mid,
                )
            continue
        if _same_as_logged(state, _local_day(msg, now, zone_for), parsed):
            continue  # the same weight again: one confirmation is enough
        zone = zone_for(instant(msg.get("timestamp") or now))
        day, previous = record(state, msg, parsed, now, zone)
        text_ack = ack_text(state, day, previous)
        if not is_weight_message(text):
            # Only a Reply to the prompt gets here; the review loop never sees it.
            text_ack += (
                " If the rest of your message was about a workout, send that part"
                " on its own so it reaches the check-in."
            )
        enqueue(state, "ack:" + mid, text_ack, now, "ack", reply_to=mid)
        recorded += 1
    return recorded


def prune(state, now):
    for key in [
        k
        for k, e in state["outbox"].items()
        if e["status"] in ("sent", "expired")
        and now - instant(e["created_at"]) > OUTBOX_RETENTION
    ]:
        del state["outbox"][key]


def in_quiet_hours(zone, now, quiet_start=22, quiet_end=8):
    hour = now.astimezone(ZoneInfo(zone)).hour
    return hour >= quiet_start or hour < quiet_end


def deliver(
    state,
    api,
    save,
    now,
    zone,
    quiet_start=22,
    quiet_end=8,
    window_open=False,
    history_after=None,
):
    """Same claim-before-POST contract as the workout review outbox.

    window_open: the configured morning weigh-in window is active. Like the existing
    next-morning check, that requested window is the only exception to overnight quiet
    hours, for the prompt and for acknowledgements sent inside it.
    history_after: where reconciliation searches Discord history after a failed
    send; defaults to the weigh-in cursor. The evening food-log reminder
    has no cursor and passes its own.
    """
    quiet = in_quiet_hours(zone, now, quiet_start, quiet_end)
    sent = uncertain = 0
    for e in state["outbox"].values():
        if e["status"] in ("sent", "expired"):
            continue
        if e["status"] in ("attempted", "uncertain"):
            if not reconcile_event(e, api):
                e["status"] = "uncertain"
                uncertain += 1
            save(state)
            continue
        if now >= instant(e["expires_at"]):
            e["status"] = "expired"
            save(state)
            continue
        if e.get("not_before") and now < instant(e["not_before"]):
            continue
        if quiet and not window_open:
            continue
        if sent >= MAX_SENDS_PER_RUN:
            break
        e.update(
            status="attempted",
            history_after=history_after or state["cursor"],
            attempted_at=now.isoformat(),
        )
        save(state)  # durable claim before the network write
        if e["status"] == "expired":
            continue
        try:
            message = api.send(e)
        except Exception as exc:  # noqa: BLE001 - any send error is kept as pending or uncertain, never lost
            # Only a definite rate limit is safe to retry; anything else may have been delivered.
            e["status"] = "pending" if str(exc) == "discord_http_429" else "uncertain"
            uncertain += e["status"] == "uncertain"
            save(state)
            continue
        e.update(
            status="sent",
            message_id=str(message["id"]),
            sent_at=message.get("timestamp") or now.isoformat(),
        )
        save(state)
        sent += 1
    return {"sent": sent, "uncertain": uncertain}


class BodyweightStore:
    def __init__(self, db, athlete):
        self.db, self.athlete = db, athlete
        self.loaded = None

    def load(self):
        root = StateStore(self.db, self.athlete).job_root(KEY)
        self.loaded = copy.deepcopy(root.get(KEY))
        return root

    def save(self, state):
        # Only this key changes, and what others wrote to it since load is kept.
        StateStore(self.db, self.athlete).save_merged(KEY, self.loaded, state)
        self.loaded = copy.deepcopy(state)


def tick(store, api, cfg, now=None, dry_run=False):
    if not cfg["enabled"]:
        return {"status": "disabled"}
    now = now or datetime.now(UTC)
    root = store.load()
    review = root.get(STATE_KEY)
    if not review or review["channel_id"] == APP_SCOPE:
        return {"status": "not_initialized"}
    if review["channel_id"] != api.channel or review["user_id"] != api.user:
        raise ValueError("discord_scope_mismatch")
    # First enabled run starts at the review loop's cursor: old chat is never imported.
    state = root.get(KEY) or new_state(now, api.channel, api.user, review.get("cursor"))
    if state["channel_id"] == APP_SCOPE:
        state.update(
            channel_id=str(api.channel),
            user_id=str(api.user),
            cursor=str(review.get("cursor") or "0"),
        )
    if state["channel_id"] != api.channel or state["user_id"] != api.user:
        raise ValueError("discord_scope_mismatch")
    if getattr(api, "bot_id", None) is None:
        api.check()
    approval = approved(root)
    zone_for = lambda moment: zone_at(approval, moment)  # noqa: E731
    messages = api.messages(state["cursor"])
    # Recover prompt message IDs first so a reply to a lost receipt still routes.
    for event in state["outbox"].values():
        if event["status"] in ("attempted", "uncertain"):
            reconcile_event(event, api)
    recorded = consume(state, messages, now, zone_for)
    if messages:
        state["cursor"] = str(max(int(m["id"]) for m in messages))
    zone = zone_for(now)
    schedule_prompt(state, cfg, zone, now)
    prune(state, now)
    if dry_run:
        return {
            "status": "dry_run",
            "recorded": recorded,
            "pending": sum(e["status"] == "pending" for e in state["outbox"].values()),
        }
    store.save(state)
    start, end, _ = prompt_window(cfg, zone, now)
    result = deliver(
        state,
        api,
        store.save,
        now,
        zone,
        review.get("quiet_start", 22),
        review.get("quiet_end", 8),
        window_open=start <= now < end,
    )
    return {
        "status": "attention_required" if result["uncertain"] else "completed",
        "recorded": recorded,
        **result,
    }
