"""Shared read-only Metrics Overview orchestrator for both the iOS API
(``GET /v1/metrics/overview``) and CLI (``trainer query metrics``).

Calls ``strength_analytics``, ``benchmarks``, and ``performance_analytics`` on
one consistent DB snapshot so the phone and AI coach see identical numbers.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
import json
from typing import Any
from zoneinfo import ZoneInfo

from trainer import (
    benchmarks,
    bodyweight,
    nutrition,
    performance_analytics,
    settings,
    state_store,
    strength_analytics,
)
from trainer.trainer_core import LIFT_SOURCES, workout_effort

UTC = timezone.utc

VALID_WINDOWS = {
    "30d": 30,
    "90d": 90,
    "180d": 180,
    "365d": 365,
}
VALID_MODES = ("current", "peak")


def _parse_local_date(value: Any) -> date | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def _extract_checkin_efforts(review_state: dict[str, Any] | None) -> dict[str, float]:
    out: dict[str, float] = {}
    sessions = (review_state or {}).get("sessions") or {}
    for session in sessions.values():
        eff = workout_effort(session)
        if not eff or eff.get("athlete_reply") is None:
            continue
        val = float(eff["athlete_reply"])
        for alias in session.get("aliases") or ():
            src = alias.get("source")
            eid = alias.get("external_id")
            if src and eid:
                out[f"{src}:{eid}"] = val
            if eid:
                out[str(eid)] = val
    return out


def _collect_weights_lb(
    bw_state: dict[str, Any] | None,
    daily_rows: list[dict[str, Any]],
) -> dict[date, float]:
    """Combine daily_metrics HealthKit weights with self-reported bodyweight_v1 weigh-ins."""
    weights: dict[date, float] = {}
    for row in daily_rows:
        d = _parse_local_date(row.get("date"))
        kg = bodyweight.healthkit_kg(row.get("weight_kg"))
        if d is not None and kg is not None:
            weights[d] = round(kg * bodyweight.LB_PER_KG, 2)

    entries = (bw_state or {}).get("entries") or {}
    for day_str, rec in entries.items():
        d = _parse_local_date(day_str)
        if d is None or not isinstance(rec, dict):
            continue
        lb = rec.get("weight_lb")
        if lb is None and rec.get("weight_kg") is not None:
            lb = float(rec["weight_kg"]) * bodyweight.LB_PER_KG
        if lb is not None and float(lb) > 0:
            weights[d] = round(float(lb), 2)
    return weights


def _collect_food_by_day(
    food_rows: list[dict[str, Any]],
) -> dict[date, list[dict[str, Any]]]:
    by_day: dict[date, list[dict[str, Any]]] = defaultdict(list)
    for row in food_rows:
        d = _parse_local_date(row.get("local_date"))
        if d is None:
            continue
        nut = row.get("nutrients") or {}
        if isinstance(nut, str):
            nut = json.loads(nut)
        by_day[d].append(
            {
                "nutrients": nut,
                "tolerance": float(
                    row.get("tolerance") or nutrition.ESTIMATE_TOLERANCE
                ),
            }
        )
    return by_day


def _relative_strength_change(
    strength_report: dict[str, Any],
    bw_by_day_kg: dict[date, float],
    today: date,
) -> float | None:
    """60-day % change in bodyweight-adjusted strength (e1RM / BW^(2/3)).

    Averages each recently trained lift's e1RM change, then removes the part
    explained by bodyweight. ``None`` without both lifts and weigh-ins at each end.
    """
    changes = [
        ex["progression_60d_pct"]
        for ex in strength_report["exercises"].values()
        if ex.get("status") == "active" and ex.get("progression_60d_pct") is not None
    ]
    now_kg = strength_analytics._lookup_bodyweight_kg(today, bw_by_day_kg, None)
    then_kg = strength_analytics._lookup_bodyweight_kg(
        today - timedelta(days=strength_analytics.GHOST_OFFSET_DAYS), bw_by_day_kg, None
    )
    if not changes or not now_kg or not then_kg:
        return None
    lift_ratio = 1.0 + (sum(changes) / len(changes)) / 100.0
    return round((lift_ratio / (now_kg / then_kg) ** (2.0 / 3.0) - 1.0) * 100.0, 1)


def _downsample_chart_series(
    items: list[dict[str, Any]], max_points: int = 185
) -> list[dict[str, Any]]:
    """Bound chart payload size on 365d windows while always preserving first and latest points."""
    if len(items) <= max_points:
        return items
    stride = (len(items) + max_points - 1) // max_points
    sampled = items[::stride]
    if sampled[-1] is not items[-1]:
        sampled.append(items[-1])
    return sampled


def build_metrics_overview(
    cur,
    athlete: str,
    *,
    window_days: int = 90,
    baseline: str = "trained",
    mode: str = "current",
    now: datetime | None = None,
) -> dict[str, Any]:
    """Read athlete data from ``cur`` and compute the complete Metrics Overview payload."""
    if baseline not in benchmarks.VALID_BASELINES:
        raise ValueError("invalid_baseline")
    if mode not in VALID_MODES:
        raise ValueError("invalid_mode")
    if not isinstance(window_days, int) or not 7 <= window_days <= 365:
        raise ValueError("invalid_window")

    now_utc = now.astimezone(UTC) if now is not None else datetime.now(UTC)

    cur.execute(
        """SELECT athlete_id, name, dob, sex, height_cm, home_tz, current_tz, unit_pref
           FROM athlete WHERE athlete_id=%s""",
        (athlete,),
    )
    athlete_row = cur.fetchone()
    if not athlete_row:
        raise LookupError("athlete_unavailable")
    athlete_row = dict(athlete_row)

    zone_name = (
        athlete_row.get("current_tz")
        or athlete_row.get("home_tz")
        or settings.get("athlete", "time_zone")
        or "America/Los_Angeles"
    )
    tz = ZoneInfo(zone_name)
    today = now_utc.astimezone(tz).date()

    lookback_start_date = today - timedelta(days=window_days + 45)
    lookback_start_ts = datetime.combine(
        lookback_start_date, datetime.min.time(), tzinfo=tz
    ).astimezone(UTC)

    cur.execute(
        """SELECT source, external_id, workout_type, start_time, end_time,
                  duration_min, distance_meters, active_kcal, avg_heart_rate_bpm,
                  effort_score_user, effort_score_estimated
           FROM workout
           WHERE athlete_id=%s AND start_time >= %s
           ORDER BY start_time ASC""",
        (athlete, lookback_start_ts),
    )
    workouts = [dict(r) for r in cur.fetchall()]

    cur.execute(
        """SELECT source, external_id, workout_external_id, exercise_id, exercise_title,
                  weight_kg, reps, rpe, set_type, set_order, performed_at
           FROM lift_set
           WHERE athlete_id=%s AND source = ANY(%s)
           ORDER BY performed_at ASC""",
        (athlete, list(LIFT_SOURCES)),
    )
    lift_sets = [dict(r) for r in cur.fetchall()]

    cur.execute(
        """SELECT date, resting_hr_bpm, hrv_sdnn_ms, vo2_max, weight_kg, sleep_hours
           FROM daily_metrics
           WHERE athlete_id=%s AND date >= %s
           ORDER BY date ASC""",
        (athlete, lookback_start_date),
    )
    daily_rows = [dict(r) for r in cur.fetchall()]

    cur.execute(
        """SELECT local_date, nutrients, tolerance
           FROM food_log
           WHERE athlete_id=%s AND local_date >= %s
           ORDER BY local_date ASC""",
        (athlete, today - timedelta(days=window_days + 14)),
    )
    food_rows = [dict(r) for r in cur.fetchall()]

    bw_state = state_store.read_key(cur, athlete, bodyweight.KEY) or {}
    review_state = state_store.read_key(cur, athlete, "post_workout_review_v1") or {}
    goals_state = state_store.read_key(cur, athlete, "athlete_goals_v1") or {}

    weights_lb = _collect_weights_lb(bw_state, daily_rows)
    bw_by_day_kg = {
        d: round(lb / bodyweight.LB_PER_KG, 2) for d, lb in weights_lb.items()
    }
    latest_bw_kg = None
    for d in sorted(bw_by_day_kg.keys(), reverse=True):
        if d <= today:
            latest_bw_kg = bw_by_day_kg[d]
            break

    checkin_efforts = _extract_checkin_efforts(review_state)
    food_by_day = _collect_food_by_day(food_rows)
    protein_rule = nutrition.protein_target_rule(goals_state)

    strength_report = strength_analytics.analyze_strength(
        lift_sets,
        as_of=now_utc,
        bw_by_day_kg=bw_by_day_kg,
        fallback_bw_kg=latest_bw_kg,
        mode=mode,
    )
    benchmark_report = benchmarks.evaluate_strength_benchmarks(
        strength_report,
        bw_kg=latest_bw_kg,
        sex=athlete_row.get("sex"),
        dob=athlete_row.get("dob"),
        baseline=baseline,
        mode=mode,
        as_of=now_utc,
    )

    load_series = performance_analytics.compute_load_and_acwr(
        workouts,
        today=today,
        window_days=window_days,
        zone_name=zone_name,
        checkin_efforts=checkin_efforts,
    )
    aerobic_series = performance_analytics.compute_aerobic_efficiency(
        workouts,
        today=today,
        window_days=window_days,
        zone_name=zone_name,
    )
    recovery_series = performance_analytics.compute_recovery_band(
        daily_rows,
        today=today,
        window_days=window_days,
        acwr_zone=load_series["current"]["zone"],
    )
    body_nutrition_series = performance_analytics.compute_body_nutrition_series(
        weights_lb,
        food_by_day,
        today=today,
        window_days=window_days,
        protein_rule=protein_rule,
    )

    body_nutrition_series["relative_strength_60d_pct"] = _relative_strength_change(
        strength_report, bw_by_day_kg, today
    )

    resolved_age = benchmark_report["profile"]["age"]
    vo2_benchmark = benchmarks.score_vo2_max(
        recovery_series["latest"]["vo2_max"],
        athlete_row.get("sex"),
        resolved_age,
    )

    # Merge benchmark strength scores into spider axes
    spider_axes = []
    for axis_row in strength_report["axes"]:
        ax = axis_row["axis"]
        scores = benchmark_report["axis_scores"].get(ax) or {}
        spider_axes.append(
            {
                **axis_row,
                "current_strength_score": scores.get("current_strength_score"),
                "ghost_60d_score": scores.get("ghost_60d_score"),
                "strength_baseline": scores.get("strength_baseline"),
            }
        )

    if window_days > 180:
        load_series = {
            **load_series,
            "daily": _downsample_chart_series(load_series["daily"], max_points=185),
        }
        recovery_series = {
            **recovery_series,
            "days": _downsample_chart_series(recovery_series["days"], max_points=185),
        }

    window_label = f"{window_days}d"
    return {
        "version": 1,
        "generated_at": now_utc.isoformat(timespec="seconds"),
        "window": window_label,
        "window_days": window_days,
        "baseline": baseline,
        "mode": mode,
        "time_zone": zone_name,
        "summary": {
            "composite_strength_percentile": benchmark_report["composite_percentile"],
            "composite_strength_tier": benchmark_report["composite_tier"],
            "dots": benchmark_report["dots"]["dots"],
            "ipf_gl": benchmark_report["dots"]["ipf_gl"],
            "dots_openpl_percentile": benchmark_report["dots"][
                "openpowerlifting_percentile"
            ],
            "vo2_max": vo2_benchmark["vo2_max"],
            "vo2_max_percentile": vo2_benchmark["percentile"],
            "vo2_max_tier": vo2_benchmark["tier"],
            "acwr": load_series["current"]["acwr"],
            "acwr_zone": load_series["current"]["zone"],
            "weekly_load_au": load_series["current"]["weekly_total_au"],
            "fatigue_flag": recovery_series["latest"]["fatigue_flag"],
            "data_coverage": {
                "lift_sets": len(lift_sets),
                "workouts": len(workouts),
                "qualifying_runs": aerobic_series["qualifying_runs"],
                "recovery_days": len(recovery_series["days"]),
                "effort_imputed_pct": load_series["effort_coverage"]["imputed_pct"],
                "profile_missing_fields": benchmark_report["missing_fields"],
            },
        },
        "spider": {
            "as_of": strength_report["as_of"],
            "ghost_as_of": strength_report["ghost_as_of"],
            "axes": spider_axes,
            "balance_ratios": strength_report["balance_ratios"],
        },
        "benchmarks": {
            "status": benchmark_report["status"],
            "missing_fields": benchmark_report["missing_fields"],
            "profile": benchmark_report["profile"],
            "baseline": baseline,
            "mode": mode,
            "composite_percentile": benchmark_report["composite_percentile"],
            "composite_tier": benchmark_report["composite_tier"],
            "dots": benchmark_report["dots"],
            "vo2_max": vo2_benchmark,
            "lifts": benchmark_report["lifts"],
            "reference_percentiles": benchmark_report["reference_percentiles"],
            "attributions": benchmark_report["attributions"],
        },
        "load_series": load_series,
        "aerobic_series": aerobic_series,
        "recovery_series": recovery_series,
        "body_nutrition_series": body_nutrition_series,
    }
