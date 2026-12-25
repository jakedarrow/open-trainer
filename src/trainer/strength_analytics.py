"""Pure-function strength analytics: rolling 42d RPE-adjusted e1RM, 6-axis body-group
aggregation, 60-day ghost snapshots, and fractional weekly hard-set volume.

Zero database, network, or HTTP side effects. Designed to process 10,000+ lift_set
rows in well under 150 ms.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
import math
from typing import Any

from trainer import exercise_library
from trainer.trainer_core import instant

UTC = timezone.utc

AXES = ("chest", "back", "shoulders", "arms", "quads", "posterior")
AXIS_LABELS = {
    "chest": "Chest",
    "back": "Back",
    "shoulders": "Shoulders",
    "arms": "Arms",
    "quads": "Quads",
    "posterior": "Posterior",
}

CURRENT_WINDOW_DAYS = 42
GHOST_OFFSET_DAYS = 60
STALE_DECAY_RATE_PER_DAY = 0.0025  # ~7% per 30 days past the 42-day grace window
STALE_DECAY_FLOOR = 0.65
MAX_E1RM_REPS = 12
SYNERGIST_SET_WEIGHT = 0.5

# Fraction of athlete bodyweight moved during bodyweight-loaded strength exercises.
# Added external weight (weight_kg) is summed on top of bw_kg * fraction.
BODYWEIGHT_LOAD_FACTOR = {
    "ex_pull_up": 1.0,
    "ex_chin_up": 1.0,
    "ex_chest_dip": 1.0,
    "ex_triceps_dip": 1.0,
    "ex_bench_dip": 0.70,
    "ex_push_up": 0.65,
    "ex_decline_push_up": 0.72,
    "ex_pistol_squat": 1.0,
    "ex_bulgarian_split_squat_bw": 0.75,
    "ex_glute_bridge": 0.55,
    "ex_single_leg_calf_raise": 1.0,
}

# Mechanical equivalence ratios to canonical benchmark anchors so non-barbell
# variants still score honestly on the 6-axis strength spider graph.
EXERCISE_TO_BENCHMARK_ANCHOR = {
    # Chest -> bench
    "ex_bench_press": ("bench", 1.00),
    "ex_incline_bench_press_barbell": ("bench", 0.85),
    "ex_db_bench_press": (
        "bench",
        0.85,
    ),  # assumes total DB pair or combined load; scaled gently
    "ex_incline_dumbbell_press": ("bench", 0.78),
    "ex_db_floor_press": ("bench", 0.82),
    "ex_chest_press_machine": ("bench", 0.95),
    "ex_incline_chest_press_machine": ("bench", 0.85),
    "ex_decline_chest_press_machine": ("bench", 1.02),
    "ex_iso_lateral_chest_press": ("bench", 0.92),
    "ex_cable_bench_press": ("bench", 0.82),
    "ex_chest_dip": ("dip", 1.00),
    "ex_push_up": ("bench", 0.90),
    "ex_decline_push_up": ("bench", 0.90),
    # Back -> pull_up / row
    "ex_pull_up": ("pull_up", 1.00),
    "ex_chin_up": ("pull_up", 1.04),
    "ex_lat_pulldown": ("pull_up", 0.88),
    "ex_bent_over_row": ("row", 1.00),
    "ex_pendlay_row": ("row", 1.00),
    "ex_t_bar_row": ("row", 1.05),
    "ex_chest_supported_row": ("row", 0.92),
    "ex_chest_supported_row_db": ("row", 0.82),
    "ex_seated_cable_row": ("row", 0.95),
    # Shoulders -> overhead_press
    "ex_overhead_press": ("overhead_press", 1.00),
    "ex_seated_ohp_barbell": ("overhead_press", 1.05),
    "ex_shoulder_press_db": ("overhead_press", 0.88),
    "ex_arnold_press": ("overhead_press", 0.82),
    "ex_shoulder_press_machine": ("overhead_press", 0.95),
    # Arms -> dip / curl
    "ex_triceps_dip": ("dip", 1.00),
    "ex_bicep_curl_cable": ("curl", 1.00),
    "ex_skullcrusher_barbell": ("curl", 1.10),
    "ex_skullcrusher_db": ("curl", 1.00),
    "ex_triceps_pushdown": ("curl", 1.15),
    "ex_triceps_rope_pushdown": ("curl", 1.05),
    # Quads -> squat
    "ex_barbell_squat": ("squat", 1.00),
    "ex_front_squat": ("squat", 0.82),
    "ex_leg_press": ("squat", 1.85),
    "ex_pendulum_squat": ("squat", 0.95),
    "ex_bulgarian_split_squat": ("squat", 0.55),
    "ex_db_lunge": ("squat", 0.55),
    "ex_reverse_lunge": ("squat", 0.55),
    "ex_pistol_squat": ("squat", 0.65),
    "ex_leg_extension": ("squat", 0.55),
    # Posterior -> deadlift / rdl
    "ex_barbell_deadlift": ("deadlift", 1.00),
    "ex_romanian_deadlift_bb": ("rdl", 1.00),
    "ex_romanian_deadlift_db": ("rdl", 0.85),
    "ex_seated_leg_curl": ("rdl", 0.50),
    "ex_glute_bridge": ("rdl", 0.70),
    "ex_back_extension": ("rdl", 0.55),
}

_MUSCLE_TO_AXIS = {
    "chest": "chest",
    "upper_chest": "chest",
    "latissimus_dorsi": "back",
    "lats": "back",
    "rhomboids": "back",
    "upper_back": "back",
    "anterior_deltoid": "shoulders",
    "deltoids": "shoulders",
    "rear_deltoid": "shoulders",
    "rotator_cuff": "shoulders",
    "biceps": "arms",
    "triceps": "arms",
    "quadriceps": "quads",
    "adductors": "quads",
    "glutes": "posterior",
    "hamstrings": "posterior",
    "lower_back": "posterior",
    "erector_spinae": "posterior",
    "hip_abductors": "posterior",
    "calves": "posterior",
    "gastrocnemius": "posterior",
    "soleus": "posterior",
    "core": "posterior",
    "hip_flexors": "quads",
}


def axis_weights(
    exercise_id: str | None,
    entry: dict[str, Any] | None = None,
    exercise_title: str | None = None,
) -> dict[str, float]:
    """Map an exercise to fractional weights across the 6 anatomical axes.

    Primary target axis receives ``1.0``; secondary synergist axes receive ``0.5``.
    Guaranteed to return at least one ``1.0`` primary axis for every strength
    exercise in ``exercise_taxonomy.json``.
    """
    if entry is not None:
        pattern = entry.get("movement_pattern") or ""
        muscles = list(entry.get("primary_muscles") or ())
        weights: dict[str, float] = {}

        if pattern in ("horizontal_push", "incline_push"):
            weights["chest"] = 1.0
            if any(m in muscles for m in ("anterior_deltoid", "deltoids")):
                weights["shoulders"] = SYNERGIST_SET_WEIGHT
            if "triceps" in muscles:
                weights["arms"] = SYNERGIST_SET_WEIGHT
            return weights

        if pattern == "horizontal_push_isolation":
            weights["chest"] = 1.0
            if any(m in muscles for m in ("anterior_deltoid", "deltoids")):
                weights["shoulders"] = SYNERGIST_SET_WEIGHT
            return weights

        if pattern == "dip":
            first_is_chest = bool(muscles and muscles[0] in ("chest", "upper_chest"))
            if first_is_chest:
                weights["chest"] = 1.0
                weights["arms"] = SYNERGIST_SET_WEIGHT
                weights["shoulders"] = SYNERGIST_SET_WEIGHT
            else:
                weights["arms"] = 1.0
                if any(m in muscles for m in ("chest", "upper_chest")):
                    weights["chest"] = SYNERGIST_SET_WEIGHT
                if any(m in muscles for m in ("anterior_deltoid", "deltoids")):
                    weights["shoulders"] = SYNERGIST_SET_WEIGHT
            return weights

        if pattern in ("vertical_pull", "horizontal_pull"):
            weights["back"] = 1.0
            if "biceps" in muscles:
                weights["arms"] = SYNERGIST_SET_WEIGHT
            if any(m in muscles for m in ("rear_deltoid", "deltoids")):
                weights["shoulders"] = SYNERGIST_SET_WEIGHT
            return weights

        if pattern == "horizontal_pull_external_rotation":
            weights["shoulders"] = 1.0
            if any(
                m in muscles for m in ("rhomboids", "upper_back", "latissimus_dorsi")
            ):
                weights["back"] = SYNERGIST_SET_WEIGHT
            return weights

        if pattern in ("shoulder_extension_isolation", "scapular_elevation"):
            return {"back": 1.0}

        if pattern == "vertical_push":
            weights["shoulders"] = 1.0
            if "triceps" in muscles:
                weights["arms"] = SYNERGIST_SET_WEIGHT
            if any(m in muscles for m in ("upper_chest", "chest")):
                weights["chest"] = SYNERGIST_SET_WEIGHT
            return weights

        if pattern == "shoulder_abduction_isolation":
            return {"shoulders": 1.0}

        if pattern in ("elbow_flexion_isolation", "elbow_extension_isolation"):
            return {"arms": 1.0}

        if pattern in (
            "bilateral_knee_dominant",
            "single_leg_knee_dominant",
            "knee_extension_isolation",
            "locomotion_conditioning",
        ):
            weights["quads"] = 1.0
            if any(m in muscles for m in ("glutes", "hamstrings")):
                weights["posterior"] = SYNERGIST_SET_WEIGHT
            return weights

        if pattern == "hip_adduction_isolation":
            return {"quads": 1.0, "posterior": SYNERGIST_SET_WEIGHT}

        if pattern in (
            "hip_hinge",
            "hip_extension_bridge",
            "knee_flexion_isolation",
            "posterior_chain_endurance",
            "hip_abduction_isolation",
            "ankle_plantarflexion",
        ):
            weights["posterior"] = 1.0
            if any(m in muscles for m in ("upper_back", "latissimus_dorsi")):
                weights["back"] = SYNERGIST_SET_WEIGHT
            return weights

        if pattern in ("trunk_flexion", "trunk_isometric"):
            weights["posterior"] = 1.0
            if "triceps" in muscles:
                weights["arms"] = SYNERGIST_SET_WEIGHT
            return weights

        # Generic fallback from primary_muscles
        for i, m in enumerate(muscles):
            axis = _MUSCLE_TO_AXIS.get(m)
            if axis:
                weights.setdefault(axis, 1.0 if i == 0 else SYNERGIST_SET_WEIGHT)
        if weights:
            return weights

    # Keyword fallback for user-created custom exercises not in exercise_taxonomy.json
    title = (exercise_title or exercise_id or "").casefold()
    if any(k in title for k in ("bench", "chest", "pec", "fly", "push up", "push-up")):
        return {"chest": 1.0, "shoulders": 0.5, "arms": 0.5}
    if any(
        k in title
        for k in ("pull up", "pull-up", "chin", "row", "lat", "pulldown", "shrug")
    ):
        return {"back": 1.0, "arms": 0.5}
    if any(
        k in title
        for k in (
            "overhead",
            "ohp",
            "shoulder",
            "delt",
            "lateral raise",
            "arnold",
            "face pull",
        )
    ):
        return {"shoulders": 1.0, "arms": 0.5}
    if any(
        k in title
        for k in ("curl", "bicep", "tricep", "skull", "pushdown", "dip", "hammer")
    ):
        return {"arms": 1.0}
    if any(
        k in title
        for k in ("squat", "lunge", "leg press", "leg ext", "split squat", "quad")
    ):
        return {"quads": 1.0, "posterior": 0.5}
    if any(
        k in title
        for k in (
            "deadlift",
            "rdl",
            "hinge",
            "glute",
            "hamstring",
            "leg curl",
            "hip thrust",
            "calf",
        )
    ):
        return {"posterior": 1.0}
    return {}


def effective_load_kg(
    exercise_id: str | None,
    weight_kg: float | None,
    bodyweight_kg: float | None,
) -> float | None:
    """Compute total external + bodyweight load in kg for a set."""
    added = float(weight_kg) if weight_kg is not None else 0.0
    if added < 0:
        added = 0.0
    bw_factor = BODYWEIGHT_LOAD_FACTOR.get(exercise_id or "")
    if bw_factor is not None:
        if bodyweight_kg is not None and bodyweight_kg > 0:
            total = float(bodyweight_kg) * bw_factor + added
            return round(total, 2) if total > 0 else None
        return round(added, 2) if added > 0 else None
    return round(added, 2) if added > 0 else None


def estimate_1rm(
    weight_kg: float | None,
    reps: int | None,
    *,
    rpe: float | None = None,
    set_type: str = "normal",
    exercise_id: str | None = None,
    bodyweight_kg: float | None = None,
) -> float | None:
    """RPE/RIR-adjusted Epley estimated 1RM in kg.

    - Warmup sets return None.
    - Sets with reps <= 0 or reps > 12 return None (still count for hard-set volume).
    - When valid RPE (5.0..10.0) is present, ``effective_reps = reps + (10 - rpe)``.
    """
    if str(set_type or "normal").lower() == "warmup":
        return None
    if reps is None or isinstance(reps, bool) or reps <= 0 or reps > MAX_E1RM_REPS:
        return None
    load = effective_load_kg(exercise_id, weight_kg, bodyweight_kg)
    if load is None or load <= 0:
        return None

    eff_reps = float(reps)
    if rpe is not None and not isinstance(rpe, bool):
        rpe_f = float(rpe)
        if 5.0 <= rpe_f <= 10.0:
            eff_reps = float(reps) + max(0.0, 10.0 - rpe_f)

    if eff_reps <= 1.0:
        return round(load, 2)
    return round(load * (1.0 + eff_reps / 30.0), 2)


def _to_utc(dt: Any) -> datetime:
    parsed = instant(dt)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _lookup_bodyweight_kg(
    day: date,
    bw_by_day_kg: dict[date, float] | None,
    fallback_bw_kg: float | None,
) -> float | None:
    if bw_by_day_kg:
        vals = [
            bw_by_day_kg[day - timedelta(days=i)]
            for i in range(7)
            if (day - timedelta(days=i)) in bw_by_day_kg
        ]
        if vals:
            return sum(vals) / len(vals)
        # Nearest prior weigh-in within 30 days
        for i in range(7, 31):
            d = day - timedelta(days=i)
            if d in bw_by_day_kg:
                return bw_by_day_kg[d]
    return fallback_bw_kg


def compute_fractional_sets(
    sets: list[dict[str, Any]],
    *,
    library: dict[str, Any] | None = None,
    start: datetime | None = None,
    end: datetime | None = None,
    name_index: dict | None = None,
) -> dict[str, float]:
    """Sum fractional working hard sets across the 6 axes in ``[start, end]``.

    Excludes ``set_type == "warmup"``. Includes high-rep (>12) working sets.
    """
    lib = exercise_library.load() if library is None else library
    idx = exercise_library.name_index(lib) if name_index is None else name_index
    totals = {axis: 0.0 for axis in AXES}
    start_utc = _to_utc(start) if start is not None else None
    end_utc = _to_utc(end) if end is not None else None

    for row in sets:
        if str(row.get("set_type") or "normal").lower() == "warmup":
            continue
        ts = _to_utc(row["performed_at"])
        if start_utc is not None and ts < start_utc:
            continue
        if end_utc is not None and ts > end_utc:
            continue
        eid = _resolve_exercise_id(row, lib, idx)
        weights = axis_weights(
            eid, lib.get(eid) if eid else None, row.get("exercise_title")
        )
        for axis, w in weights.items():
            if axis in totals:
                totals[axis] += w

    return {axis: round(val, 2) for axis, val in totals.items()}


def _resolve_exercise_id(
    row: dict[str, Any], library: dict[str, Any], idx: dict
) -> str | None:
    eid = row.get("exercise_id")
    if eid and eid in library:
        return eid
    title = row.get("exercise_title")
    if title:
        resolved = exercise_library.resolve(title, library=library, index=idx)
        if resolved:
            return resolved
    return eid or None


def _snapshot_exercise_e1rms(
    grouped_points: dict[str, list[tuple[datetime, float]]],
    as_of: datetime,
) -> dict[str, dict[str, Any]]:
    """Compute Current (42d rolling with stale decay) and All-Time Peak e1RM as of ``as_of``."""
    cutoff_42d = as_of - timedelta(days=CURRENT_WINDOW_DAYS)
    out: dict[str, dict[str, Any]] = {}

    for ex_key, pts in grouped_points.items():
        up_to = [(ts, val) for ts, val in pts if ts <= as_of]
        if not up_to:
            out[ex_key] = {
                "current_e1rm_kg": None,
                "raw_last_e1rm_kg": None,
                "peak_e1rm_kg": None,
                "peak_date": None,
                "last_performed_at": None,
                "days_since_last": None,
                "delta_from_peak_pct": None,
                "status": "untested",
            }
            continue

        peak_ts, peak_val = max(up_to, key=lambda x: (x[1], x[0]))
        last_ts = max(ts for ts, _ in up_to)
        days_since = max(0, int((as_of - last_ts).total_seconds() // 86400))

        recent = [val for ts, val in up_to if ts >= cutoff_42d]
        if recent:
            current_val = max(recent)
            raw_last_val = current_val
            status = "active"
        else:
            # Best e1RM in the 14 days ending at last_performed_at, decayed past 42d
            recent_before_gap = [
                val for ts, val in up_to if ts >= last_ts - timedelta(days=14)
            ]
            raw_last_val = max(recent_before_gap)
            stale_days = max(0, days_since - CURRENT_WINDOW_DAYS)
            decay = max(
                STALE_DECAY_FLOOR, math.exp(-STALE_DECAY_RATE_PER_DAY * stale_days)
            )
            current_val = round(raw_last_val * decay, 2)
            status = "stale"

        delta_pct = (
            round(((current_val - peak_val) / peak_val) * 100.0, 1)
            if peak_val > 0
            else None
        )
        out[ex_key] = {
            "current_e1rm_kg": round(current_val, 2),
            "raw_last_e1rm_kg": round(raw_last_val, 2),
            "peak_e1rm_kg": round(peak_val, 2),
            "peak_date": peak_ts.date().isoformat(),
            "last_performed_at": last_ts.isoformat(),
            "days_since_last": days_since,
            "delta_from_peak_pct": delta_pct,
            "status": status,
        }

    return out


def _balance_ratio(numerator: float, denominator: float) -> dict[str, Any]:
    if numerator <= 0 or denominator <= 0:
        return {
            "ratio": None,
            "status": "insufficient_data",
            "first_weekly_sets": round(numerator / 4.0, 1),
            "second_weekly_sets": round(denominator / 4.0, 1),
            "target_min": 0.75,
            "target_max": 1.25,
        }
    ratio = round(numerator / denominator, 2)
    if ratio > 1.25:
        status = "lead_first"
    elif ratio < 0.75:
        status = "lead_second"
    else:
        status = "balanced"
    return {
        "ratio": ratio,
        "status": status,
        "first_weekly_sets": round(numerator / 4.0, 1),
        "second_weekly_sets": round(denominator / 4.0, 1),
        "target_min": 0.75,
        "target_max": 1.25,
    }


def analyze_strength(
    sets: list[dict[str, Any]],
    *,
    as_of: datetime | None = None,
    library: dict[str, Any] | None = None,
    bw_by_day_kg: dict[date, float] | None = None,
    fallback_bw_kg: float | None = None,
    mode: str = "current",
) -> dict[str, Any]:
    """Run full strength analytics across all historical lift_set rows.

    Returns per-exercise Current (42d) vs Peak e1RM + 60-day ghost snapshot,
    6-axis fractional weekly hard sets, progression %, and balance ratios.
    """
    now = _to_utc(as_of) if as_of is not None else datetime.now(UTC)
    ghost_as_of = now - timedelta(days=GHOST_OFFSET_DAYS)
    lib = exercise_library.load() if library is None else library
    idx = exercise_library.name_index(lib)

    grouped_points: dict[str, list[tuple[datetime, float]]] = defaultdict(list)
    meta: dict[str, dict[str, Any]] = {}

    cutoff_28d = now - timedelta(days=28)
    cutoff_56d = now - timedelta(days=56)
    cutoff_7d = now - timedelta(days=7)

    sets_28d_by_axis = {a: 0.0 for a in AXES}
    sets_28d_primary_by_axis = {a: 0.0 for a in AXES}
    sets_prev_28d_by_axis = {a: 0.0 for a in AXES}
    sets_7d_by_axis = {a: 0.0 for a in AXES}
    sets_28d_by_ex: dict[str, float] = defaultdict(float)

    for row in sets:
        ts = _to_utc(row["performed_at"])
        if ts > now:
            continue
        eid = _resolve_exercise_id(row, lib, idx)
        title = (
            (lib[eid]["hevy_name"] if eid and eid in lib else None)
            or row.get("exercise_title")
            or eid
            or "Unknown Exercise"
        )
        ex_key = eid or f"custom:{exercise_library.exercise_name(title)}"
        entry = lib.get(eid) if eid else None
        weights = axis_weights(eid, entry, title)

        if ex_key not in meta:
            primary_axis = next((a for a, w in weights.items() if w >= 1.0), None)
            meta[ex_key] = {
                "exercise_id": eid,
                "title": title,
                "primary_axis": primary_axis,
                "axis_weights": weights,
            }

        is_warmup = str(row.get("set_type") or "normal").lower() == "warmup"
        if not is_warmup:
            if ts >= cutoff_28d:
                sets_28d_by_ex[ex_key] += 1.0
                for axis, w in weights.items():
                    if axis in sets_28d_by_axis:
                        sets_28d_by_axis[axis] += w
                        if w >= 1.0:
                            sets_28d_primary_by_axis[axis] += 1.0
            elif ts >= cutoff_56d:
                for axis, w in weights.items():
                    if axis in sets_prev_28d_by_axis:
                        sets_prev_28d_by_axis[axis] += w
            if ts >= cutoff_7d:
                for axis, w in weights.items():
                    if axis in sets_7d_by_axis:
                        sets_7d_by_axis[axis] += w

        bw_kg = _lookup_bodyweight_kg(ts.date(), bw_by_day_kg, fallback_bw_kg)
        e1rm = estimate_1rm(
            row.get("weight_kg"),
            row.get("reps"),
            rpe=row.get("rpe"),
            set_type=row.get("set_type", "normal"),
            exercise_id=eid,
            bodyweight_kg=bw_kg,
        )
        if e1rm is not None:
            grouped_points[ex_key].append((ts, e1rm))

    now_snap = _snapshot_exercise_e1rms(grouped_points, now)
    ghost_snap = _snapshot_exercise_e1rms(grouped_points, ghost_as_of)

    exercises_out: dict[str, dict[str, Any]] = {}
    for ex_key, m in meta.items():
        cur = now_snap.get(
            ex_key,
            {
                "current_e1rm_kg": None,
                "raw_last_e1rm_kg": None,
                "peak_e1rm_kg": None,
                "peak_date": None,
                "last_performed_at": None,
                "days_since_last": None,
                "delta_from_peak_pct": None,
                "status": "untested",
            },
        )
        gh = ghost_snap.get(ex_key, {})
        ghost_val = gh.get("current_e1rm_kg")
        active_val = cur["peak_e1rm_kg"] if mode == "peak" else cur["current_e1rm_kg"]
        prog_pct = (
            round(((cur["current_e1rm_kg"] - ghost_val) / ghost_val) * 100.0, 1)
            if cur["current_e1rm_kg"] is not None and ghost_val and ghost_val > 0
            else None
        )
        exercises_out[ex_key] = {
            **m,
            **cur,
            "selected_e1rm_kg": active_val,
            "ghost_60d_e1rm_kg": ghost_val,
            "progression_60d_pct": prog_pct,
            "weekly_hard_sets": round(sets_28d_by_ex.get(ex_key, 0.0) / 4.0, 1),
        }

    axes_out: list[dict[str, Any]] = []
    for axis in AXES:
        axis_exercises = [
            ex for ex in exercises_out.values() if axis in ex["axis_weights"]
        ]
        # Primary exercises first, then by weekly sets / e1rm
        axis_exercises.sort(
            key=lambda e: (
                0 if e["axis_weights"].get(axis, 0.0) >= 1.0 else 1,
                -(e["weekly_hard_sets"] or 0.0),
                -(e["selected_e1rm_kg"] or 0.0),
            )
        )
        primary_progs = [
            e["progression_60d_pct"]
            for e in axis_exercises
            if e["axis_weights"].get(axis, 0.0) >= 1.0
            and e["progression_60d_pct"] is not None
        ]
        prog_pct = (
            round(sum(primary_progs) / len(primary_progs), 1) if primary_progs else None
        )
        weekly_sets = round(sets_28d_by_axis[axis] / 4.0, 1)
        prev_weekly_sets = round(sets_prev_28d_by_axis[axis] / 4.0, 1)
        axes_out.append(
            {
                "axis": axis,
                "label": AXIS_LABELS[axis],
                "weekly_hard_sets": weekly_sets,
                "prev_4w_hard_sets": prev_weekly_sets,
                "last_7d_hard_sets": round(sets_7d_by_axis[axis], 1),
                "progression_pct": prog_pct,
                "status": (
                    "active"
                    if any(
                        e["status"] == "active"
                        and e["axis_weights"].get(axis, 0.0) >= 1.0
                        for e in axis_exercises
                    )
                    else "stale"
                    if any(
                        e["status"] == "stale"
                        and e["axis_weights"].get(axis, 0.0) >= 1.0
                        for e in axis_exercises
                    )
                    else "untested"
                ),
                "exercises": [
                    {
                        "exercise_id": e["exercise_id"],
                        "title": e["title"],
                        "contribution": e["axis_weights"].get(axis, 0.0),
                        "current_e1rm_kg": e["current_e1rm_kg"],
                        "peak_e1rm_kg": e["peak_e1rm_kg"],
                        "peak_date": e["peak_date"],
                        "delta_from_peak_pct": e["delta_from_peak_pct"],
                        "ghost_60d_e1rm_kg": e["ghost_60d_e1rm_kg"],
                        "progression_60d_pct": e["progression_60d_pct"],
                        "weekly_hard_sets": round(
                            e["weekly_hard_sets"] * e["axis_weights"].get(axis, 0.0), 1
                        ),
                        "status": e["status"],
                    }
                    for e in axis_exercises[:12]
                ],
            }
        )

    push_sets = (
        sets_28d_primary_by_axis["chest"] + sets_28d_primary_by_axis["shoulders"]
    )
    pull_sets = sets_28d_primary_by_axis["back"]
    quad_sets = sets_28d_primary_by_axis["quads"]
    post_sets = sets_28d_primary_by_axis["posterior"]

    push_pull = _balance_ratio(push_sets, pull_sets)
    if push_pull["status"] == "lead_first":
        push_pull["label"] = "Push-dominant"
    elif push_pull["status"] == "lead_second":
        push_pull["label"] = "Pull-dominant"
    elif push_pull["status"] == "balanced":
        push_pull["label"] = "Balanced"
    else:
        push_pull["label"] = "Calibrating"

    quad_posterior = _balance_ratio(quad_sets, post_sets)
    if quad_posterior["status"] == "lead_first":
        quad_posterior["label"] = "Quad-dominant"
    elif quad_posterior["status"] == "lead_second":
        quad_posterior["label"] = "Posterior-dominant"
    elif quad_posterior["status"] == "balanced":
        quad_posterior["label"] = "Balanced"
    else:
        quad_posterior["label"] = "Calibrating"

    return {
        "as_of": now.isoformat(),
        "ghost_as_of": ghost_as_of.isoformat(),
        "mode": mode,
        "exercises": exercises_out,
        "axes": axes_out,
        "balance_ratios": {
            "push_pull": push_pull,
            "quad_posterior": quad_posterior,
        },
    }
