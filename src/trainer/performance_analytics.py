"""Pure-function cross-discipline load (Foster sRPE + EWMA ACWR), aerobic
efficiency (Speed / HR), autonomic recovery band, and BW x protein analytics.

Zero database or HTTP side effects. Reuses ``trainer.bodyweight`` and
``trainer.nutrition`` helpers so zero trend/protein math is duplicated.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
import statistics
from typing import Any
from zoneinfo import ZoneInfo

from trainer import bodyweight, nutrition
from trainer.trainer_core import (
    instant,
    kind as workout_kind,
    lift_source_priority,
    overlaps,
)

UTC = timezone.utc

LAMBDA_ACUTE = 2.0 / (7.0 + 1.0)  # 0.25
LAMBDA_CHRONIC = 2.0 / (28.0 + 1.0)  # ~0.0689655
MIN_ACWR_HISTORY_DAYS = 21

MIN_AEROBIC_DURATION_MIN = 15.0
MIN_AEROBIC_DISTANCE_M = 1500.0
MIN_AEROBIC_HR_BPM = 100.0
MAX_AEROBIC_HR_BPM = 210.0

DEFAULT_EFFORT_BY_DISCIPLINE = {
    "lift": 6.5,
    "run": 6.0,
    "other": 4.0,
}

MIN_RECOVERY_BASELINE_DAYS = 5
RECOVERY_BASELINE_WINDOW_DAYS = 30
RECOVERY_ROLLING_DAYS = 7


def _to_local_date(ts: Any, tz: ZoneInfo) -> date:
    if isinstance(ts, date) and not isinstance(ts, datetime):
        return ts
    dt = instant(ts)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(tz).date()


def _pos_float(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    f = float(val)
    return f if f > 0 else None


def classify_discipline(workout: dict[str, Any]) -> str:
    k = workout_kind(workout)
    if k in ("lift", "run"):
        return k
    return "other"


def deduplicate_workouts(workouts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Collapse overlapping dual-source workouts (e.g. Apple Watch + OpenTrainer lift).

    Retains effort scores from any merged alias so Watch user effort is never lost
    when OpenTrainer is the primary lifting record.
    """
    ordered = sorted(
        workouts,
        key=lambda w: (
            lift_source_priority(w.get("source") or ""),
            instant(w["start_time"]),
        ),
    )
    groups: list[dict[str, Any]] = []
    for raw in ordered:
        row = dict(raw)
        row["kind"] = workout_kind(row) or str(row.get("workout_type") or "").lower()
        row.setdefault("_sources", {row.get("source")})
        match = next(
            (
                g
                for g in groups
                if g["kind"] in ("run", "lift")
                and row.get("source") not in g["_sources"]
                and overlaps(g, row)
            ),
            None,
        )
        if match is not None:
            match["_sources"].add(row.get("source"))
            # Merge Watch effort or HR telemetry onto the primary record if missing
            for field in (
                "effort_score_user",
                "effort_score_estimated",
                "avg_heart_rate_bpm",
                "active_kcal",
            ):
                if match.get(field) is None and row.get(field) is not None:
                    match[field] = row[field]
            continue
        groups.append(row)
    return sorted(groups, key=lambda g: instant(g["start_time"]))


def resolve_session_effort(
    workout: dict[str, Any],
    checkin_effort: float | None = None,
) -> tuple[float, str, bool]:
    """Resolve effort (0..10) using strict hierarchy:
    1. effort_score_user (Apple Watch user rating)
    2. checkin_effort (in-app / Discord post-workout check-in)
    3. effort_score_estimated (Apple Watch estimate)
    4. Modality fallback (effort_imputed = True)
    """
    user_effort = _pos_float(workout.get("effort_score_user"))
    if user_effort is not None and user_effort <= 10.0:
        return user_effort, "watch_user", False

    chk = _pos_float(checkin_effort)
    if chk is not None and chk <= 10.0:
        return chk, "checkin_reply", False

    est = _pos_float(workout.get("effort_score_estimated"))
    if est is not None and est <= 10.0:
        return est, "watch_estimated", False

    disc = classify_discipline(workout)
    return DEFAULT_EFFORT_BY_DISCIPLINE[disc], "imputed_modality", True


def classify_acwr_zone(acwr: float | None, history_days: int) -> str:
    if history_days < MIN_ACWR_HISTORY_DAYS or acwr is None:
        return "calibrating"
    if acwr < 0.80:
        return "detraining"
    if acwr <= 1.30:
        return "optimal"
    if acwr <= 1.50:
        return "caution"
    return "spike"


def compute_load_and_acwr(
    workouts: list[dict[str, Any]],
    *,
    today: date,
    window_days: int = 90,
    zone_name: str = "America/Los_Angeles",
    checkin_efforts: dict[str, float] | None = None,
) -> dict[str, Any]:
    """Compute unified cross-discipline Foster sRPE and EWMA ACWR series."""
    tz = ZoneInfo(zone_name)
    deduped = deduplicate_workouts(workouts)
    checkins = checkin_efforts or {}

    daily_by_disc: dict[date, dict[str, float]] = defaultdict(
        lambda: {"lift": 0.0, "run": 0.0, "other": 0.0}
    )
    reported_count = 0
    imputed_count = 0
    earliest_day: date | None = None

    for w in deduped:
        dur = _pos_float(w.get("duration_min"))
        if dur is None:
            continue
        day = _to_local_date(w["start_time"], tz)
        if day > today:
            continue
        key = f"{w.get('source')}:{w.get('external_id')}"
        chk_val = checkins.get(key)
        if chk_val is None:
            chk_val = checkins.get(str(w.get("external_id") or ""))
        effort, _src, imputed = resolve_session_effort(w, chk_val)
        if imputed:
            imputed_count += 1
        else:
            reported_count += 1
        disc = classify_discipline(w)
        daily_by_disc[day][disc] += dur * effort
        if earliest_day is None or day < earliest_day:
            earliest_day = day

    display_start = today - timedelta(days=window_days - 1)
    if earliest_day is None:
        return {
            "status": "calibrating",
            "history_days": 0,
            "current": {
                "acute_load": 0.0,
                "chronic_load": 0.0,
                "acwr": None,
                "zone": "calibrating",
                "weekly_total_au": 0.0,
            },
            "effort_coverage": {
                "reported_sessions": 0,
                "imputed_sessions": 0,
                "imputed_pct": 0.0,
            },
            "daily": [],
            "weekly": [],
        }

    history_days = (today - earliest_day).days + 1
    sim_start = min(earliest_day, display_start - timedelta(days=28))
    if sim_start < earliest_day:
        sim_start = earliest_day

    acute: float | None = None
    chronic: float | None = None
    daily_series: list[dict[str, Any]] = []
    weekly_buckets: dict[date, dict[str, float]] = defaultdict(
        lambda: {"lift": 0.0, "run": 0.0, "other": 0.0}
    )

    cur = sim_start
    while cur <= today:
        buckets = daily_by_disc.get(cur, {"lift": 0.0, "run": 0.0, "other": 0.0})
        total_au = buckets["lift"] + buckets["run"] + buckets["other"]
        if acute is None or chronic is None:
            acute = total_au
            chronic = total_au
        else:
            acute = total_au * LAMBDA_ACUTE + acute * (1.0 - LAMBDA_ACUTE)
            chronic = total_au * LAMBDA_CHRONIC + chronic * (1.0 - LAMBDA_CHRONIC)

        days_elapsed = (cur - earliest_day).days + 1
        acwr = round(acute / chronic, 3) if chronic > 1e-6 else None
        zone = classify_acwr_zone(acwr, days_elapsed)

        if cur >= display_start:
            daily_series.append(
                {
                    "date": cur.isoformat(),
                    "lift_au": round(buckets["lift"], 1),
                    "run_au": round(buckets["run"], 1),
                    "other_au": round(buckets["other"], 1),
                    "total_au": round(total_au, 1),
                    "acute_load": round(acute, 2),
                    "chronic_load": round(chronic, 2),
                    "acwr": acwr if days_elapsed >= MIN_ACWR_HISTORY_DAYS else None,
                    "zone": zone,
                }
            )
            wk = nutrition.week_start(cur)
            weekly_buckets[wk]["lift"] += buckets["lift"]
            weekly_buckets[wk]["run"] += buckets["run"]
            weekly_buckets[wk]["other"] += buckets["other"]

        cur += timedelta(days=1)

    weekly_series = [
        {
            "week_start": wk.isoformat(),
            "lift_au": round(vals["lift"], 1),
            "run_au": round(vals["run"], 1),
            "other_au": round(vals["other"], 1),
            "total_au": round(vals["lift"] + vals["run"] + vals["other"], 1),
        }
        for wk, vals in sorted(weekly_buckets.items())
    ]

    latest = daily_series[-1] if daily_series else None
    last_7d_total = round(sum(d["total_au"] for d in daily_series[-7:]), 1)
    total_sessions = reported_count + imputed_count
    imputed_pct = (
        round((imputed_count / total_sessions) * 100.0, 1) if total_sessions else 0.0
    )

    return {
        "status": "calibrating" if history_days < MIN_ACWR_HISTORY_DAYS else "ok",
        "history_days": history_days,
        "current": {
            "acute_load": latest["acute_load"] if latest else 0.0,
            "chronic_load": latest["chronic_load"] if latest else 0.0,
            "acwr": latest["acwr"] if latest else None,
            "zone": latest["zone"] if latest else "calibrating",
            "weekly_total_au": last_7d_total,
        },
        "effort_coverage": {
            "reported_sessions": reported_count,
            "imputed_sessions": imputed_count,
            "imputed_pct": imputed_pct,
        },
        "daily": daily_series,
        "weekly": weekly_series,
    }


def compute_aerobic_efficiency(
    workouts: list[dict[str, Any]],
    *,
    today: date,
    window_days: int = 90,
    zone_name: str = "America/Los_Angeles",
) -> dict[str, Any]:
    """Compute Speed / Heart Rate (meters per heartbeat) on qualifying steady runs."""
    tz = ZoneInfo(zone_name)
    deduped = deduplicate_workouts(workouts)
    display_start = today - timedelta(days=window_days - 1)
    all_runs: list[dict[str, Any]] = []

    for w in deduped:
        if classify_discipline(w) != "run":
            continue
        dur = _pos_float(w.get("duration_min"))
        dist = _pos_float(w.get("distance_meters"))
        hr = _pos_float(w.get("avg_heart_rate_bpm"))
        if (
            dur is None
            or dist is None
            or hr is None
            or dur < MIN_AEROBIC_DURATION_MIN
            or dist < MIN_AEROBIC_DISTANCE_M
            or not (MIN_AEROBIC_HR_BPM <= hr <= MAX_AEROBIC_HR_BPM)
        ):
            continue
        day = _to_local_date(w["start_time"], tz)
        if day > today:
            continue
        speed_m_per_min = dist / dur
        efficiency = speed_m_per_min / hr
        pace_sec_per_km = (dur * 60.0) / (dist / 1000.0)
        all_runs.append(
            {
                "date": day.isoformat(),
                "_day": day,
                "duration_min": round(dur, 1),
                "distance_meters": round(dist, 1),
                "avg_hr_bpm": round(hr, 1),
                "pace_sec_per_km": round(pace_sec_per_km, 1),
                "efficiency": round(efficiency, 4),
            }
        )

    all_runs.sort(key=lambda r: r["_day"])
    in_window = [r for r in all_runs if r["_day"] >= display_start]

    recent_30 = [
        r["efficiency"] for r in all_runs if r["_day"] > today - timedelta(days=30)
    ]
    prior_30 = [
        r["efficiency"]
        for r in all_runs
        if today - timedelta(days=60) < r["_day"] <= today - timedelta(days=30)
    ]
    delta_pct: float | None = None
    if recent_30 and prior_30:
        cur_avg = statistics.mean(recent_30)
        prev_avg = statistics.mean(prior_30)
        if prev_avg > 0:
            delta_pct = round(((cur_avg - prev_avg) / prev_avg) * 100.0, 1)
    elif len(in_window) >= 4:
        mid = len(in_window) // 2
        prev_avg = statistics.mean(r["efficiency"] for r in in_window[:mid])
        cur_avg = statistics.mean(r["efficiency"] for r in in_window[mid:])
        if prev_avg > 0:
            delta_pct = round(((cur_avg - prev_avg) / prev_avg) * 100.0, 1)

    latest_eff = in_window[-1]["efficiency"] if in_window else None
    series = [{k: v for k, v in r.items() if k != "_day"} for r in in_window]

    return {
        "status": "ok" if len(series) >= 3 else "insufficient_data",
        "qualifying_runs": len(series),
        "latest_efficiency": latest_eff,
        "delta_30d_pct": delta_pct,
        "unit": "meters_per_heartbeat",
        "runs": series,
    }


def _baseline_stats(values: list[float]) -> tuple[float | None, float | None]:
    if len(values) < MIN_RECOVERY_BASELINE_DAYS:
        return None, None
    mean = statistics.mean(values)
    sd = statistics.stdev(values) if len(values) >= 2 else 0.0
    return mean, sd


def compute_recovery_band(
    daily_metrics: list[dict[str, Any]],
    *,
    today: date,
    window_days: int = 90,
    acwr_zone: str = "calibrating",
) -> dict[str, Any]:
    """7-day rolling HRV, RHR, and Sleep against personal 30-day mean +/- 1 SD."""
    by_day: dict[date, dict[str, float | None]] = {}
    for row in daily_metrics:
        raw_d = row["date"]
        d = raw_d if isinstance(raw_d, date) else date.fromisoformat(str(raw_d)[:10])
        if d > today:
            continue
        by_day[d] = {
            "hrv": _pos_float(row.get("hrv_sdnn_ms")),
            "rhr": _pos_float(row.get("resting_hr_bpm")),
            "sleep": _pos_float(row.get("sleep_hours")),
            "vo2_max": _pos_float(row.get("vo2_max")),
        }

    display_start = today - timedelta(days=window_days - 1)
    series: list[dict[str, Any]] = []

    cur = display_start
    while cur <= today:
        rec = by_day.get(cur, {})
        hrv_7d_vals = [
            by_day[d]["hrv"]
            for d in (cur - timedelta(days=i) for i in range(RECOVERY_ROLLING_DAYS))
            if d in by_day and by_day[d]["hrv"] is not None
        ]
        rhr_7d_vals = [
            by_day[d]["rhr"]
            for d in (cur - timedelta(days=i) for i in range(RECOVERY_ROLLING_DAYS))
            if d in by_day and by_day[d]["rhr"] is not None
        ]
        sleep_7d_vals = [
            by_day[d]["sleep"]
            for d in (cur - timedelta(days=i) for i in range(RECOVERY_ROLLING_DAYS))
            if d in by_day and by_day[d]["sleep"] is not None
        ]

        hrv_base_vals = [
            by_day[d]["hrv"]
            for d in (
                cur - timedelta(days=i)
                for i in range(1, RECOVERY_BASELINE_WINDOW_DAYS + 1)
            )
            if d in by_day and by_day[d]["hrv"] is not None
        ]
        rhr_base_vals = [
            by_day[d]["rhr"]
            for d in (
                cur - timedelta(days=i)
                for i in range(1, RECOVERY_BASELINE_WINDOW_DAYS + 1)
            )
            if d in by_day and by_day[d]["rhr"] is not None
        ]

        hrv_7d = round(statistics.mean(hrv_7d_vals), 1) if hrv_7d_vals else None
        rhr_7d = round(statistics.mean(rhr_7d_vals), 1) if rhr_7d_vals else None
        sleep_7d = round(statistics.mean(sleep_7d_vals), 2) if sleep_7d_vals else None

        hrv_mean, hrv_sd = _baseline_stats(hrv_base_vals)
        rhr_mean, rhr_sd = _baseline_stats(rhr_base_vals)

        hrv_z = (
            round((hrv_7d - hrv_mean) / hrv_sd, 2)
            if hrv_7d is not None and hrv_mean is not None and hrv_sd and hrv_sd > 1e-6
            else None
        )
        rhr_z = (
            round((rhr_7d - rhr_mean) / rhr_sd, 2)
            if rhr_7d is not None and rhr_mean is not None and rhr_sd and rhr_sd > 1e-6
            else None
        )

        if any(
            v is not None
            for v in (rec.get("hrv"), rec.get("rhr"), rec.get("sleep"), hrv_7d, rhr_7d)
        ):
            series.append(
                {
                    "date": cur.isoformat(),
                    "hrv_ms": round(rec["hrv"], 1)
                    if rec.get("hrv") is not None
                    else None,
                    "hrv_7d_ms": hrv_7d,
                    "hrv_band_low": round(hrv_mean - hrv_sd, 1)
                    if hrv_mean is not None and hrv_sd is not None
                    else None,
                    "hrv_band_high": round(hrv_mean + hrv_sd, 1)
                    if hrv_mean is not None and hrv_sd is not None
                    else None,
                    "hrv_z": hrv_z,
                    "rhr_bpm": round(rec["rhr"], 1)
                    if rec.get("rhr") is not None
                    else None,
                    "rhr_7d_bpm": rhr_7d,
                    "rhr_band_low": round(rhr_mean - rhr_sd, 1)
                    if rhr_mean is not None and rhr_sd is not None
                    else None,
                    "rhr_band_high": round(rhr_mean + rhr_sd, 1)
                    if rhr_mean is not None and rhr_sd is not None
                    else None,
                    "rhr_z": rhr_z,
                    "sleep_hours": round(rec["sleep"], 2)
                    if rec.get("sleep") is not None
                    else None,
                    "sleep_7d_hours": sleep_7d,
                }
            )
        cur += timedelta(days=1)

    latest = series[-1] if series else None
    hrv_depressed = bool(
        latest and latest["hrv_z"] is not None and latest["hrv_z"] <= -1.0
    )
    rhr_elevated = bool(
        latest and latest["rhr_z"] is not None and latest["rhr_z"] >= 1.0
    )
    fatigue_flag = bool(
        acwr_zone in ("caution", "spike") and (hrv_depressed or rhr_elevated)
    )

    # Latest recorded VO2 Max across all history
    latest_vo2 = None
    latest_vo2_date = None
    for d in sorted(by_day.keys(), reverse=True):
        if by_day[d]["vo2_max"] is not None:
            latest_vo2 = round(by_day[d]["vo2_max"], 1)
            latest_vo2_date = d.isoformat()
            break

    return {
        "status": "ok" if len(series) >= 3 else "insufficient_data",
        "latest": {
            "hrv_7d_ms": latest["hrv_7d_ms"] if latest else None,
            "hrv_z": latest["hrv_z"] if latest else None,
            "hrv_depressed": hrv_depressed,
            "rhr_7d_bpm": latest["rhr_7d_bpm"] if latest else None,
            "rhr_z": latest["rhr_z"] if latest else None,
            "rhr_elevated": rhr_elevated,
            "sleep_7d_hours": latest["sleep_7d_hours"] if latest else None,
            "fatigue_flag": fatigue_flag,
            "vo2_max": latest_vo2,
            "vo2_max_date": latest_vo2_date,
        },
        "days": series,
    }


def compute_body_nutrition_series(
    weights_lb_by_day: dict[date, float],
    food_items_by_day: dict[date, list[dict[str, Any]]],
    *,
    today: date,
    window_days: int = 90,
    protein_rule: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Weekly rolling bodyweight trend + protein target hit-rate reusing bodyweight & nutrition math."""
    rule = protein_rule or {**nutrition.DEFAULT_PROTEIN_TARGET, "source": "default"}
    smoothed = bodyweight.smoothed_trend(weights_lb_by_day)

    display_start = today - timedelta(days=window_days - 1)
    first_monday = nutrition.week_start(display_start)
    last_monday = nutrition.week_start(today)

    weeks: list[dict[str, Any]] = []
    wk = first_monday
    while wk <= last_monday:
        sunday = min(wk + timedelta(days=6), today)
        avg = bodyweight.seven_day_average(weights_lb_by_day, sunday, min_days=1)
        avg_lb = avg["average_lb"]
        avg_kg = round(avg_lb / bodyweight.LB_PER_KG, 2) if avg_lb is not None else None
        # Trend weight at latest weigh-in inside this week
        week_smoothed = [
            smoothed[d]
            for d in (wk + timedelta(days=i) for i in range(7))
            if d in smoothed
        ]
        trend_lb = week_smoothed[-1] if week_smoothed else avg_lb
        trend_kg = (
            round(trend_lb / bodyweight.LB_PER_KG, 2) if trend_lb is not None else None
        )

        target_info = nutrition.weekly_target(weights_lb_by_day, wk, rule)
        target_g = target_info.get("target_g")

        days_logged = 0
        days_hit = 0
        protein_bests: list[float] = []
        for i in range(7):
            d = wk + timedelta(days=i)
            if d > today:
                break
            items = food_items_by_day.get(d) or []
            if not items:
                continue
            days_logged += 1
            tot = nutrition.combine(items, "protein_g")
            if tot is not None:
                protein_bests.append(tot["best"])
                if target_g is not None and tot["low"] >= target_g:
                    days_hit += 1

        hit_rate = round(days_hit / days_logged, 2) if days_logged > 0 else None
        if days_logged == 0:
            p_status = "unlogged"
        elif hit_rate is not None and hit_rate >= 0.7:
            p_status = "cleared"
        else:
            p_status = "short"

        if avg_lb is not None or days_logged > 0:
            weeks.append(
                {
                    "week_start": wk.isoformat(),
                    "avg_weight_lb": avg_lb,
                    "avg_weight_kg": avg_kg,
                    "trend_weight_lb": trend_lb,
                    "trend_weight_kg": trend_kg,
                    "protein_target_g": target_g,
                    "avg_protein_g": round(statistics.mean(protein_bests), 1)
                    if protein_bests
                    else None,
                    "protein_days_logged": days_logged,
                    "protein_days_hit": days_hit,
                    "protein_hit_rate": hit_rate,
                    "protein_status": p_status,
                }
            )
        wk += timedelta(days=7)

    fitted = bodyweight.fitted_rate(weights_lb_by_day, today)
    latest_bw_lb = None
    for d in sorted(weights_lb_by_day.keys(), reverse=True):
        if d <= today:
            latest_bw_lb = round(weights_lb_by_day[d], 2)
            break

    return {
        "status": "ok" if weeks else "insufficient_data",
        "latest_weight_lb": latest_bw_lb,
        "latest_weight_kg": round(latest_bw_lb / bodyweight.LB_PER_KG, 2)
        if latest_bw_lb
        else None,
        "fitted_rate_lb_per_week": fitted.get("lb_per_week"),
        "weeks": weeks,
    }
