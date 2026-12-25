"""Open-data strength & aerobic benchmark engine (OpenPowerlifting CC0 + FRIEND).

Pure functions operating on the static ``src/trainer/data/benchmarks_v1.json``
quantile table with zero runtime network access. Transparently separates
``general_pop``, ``trained``, and ``openpowerlifting`` baselines and never
guesses a missing sex or bodyweight.
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from functools import lru_cache
import json
import math
from pathlib import Path
from typing import Any

from trainer.strength_analytics import AXES, EXERCISE_TO_BENCHMARK_ANCHOR

DATA_PATH = Path(__file__).resolve().parent / "data" / "benchmarks_v1.json"
VALID_BASELINES = ("general_pop", "trained", "openpowerlifting")
OPENPL_ANCHORS = frozenset(("squat", "bench", "deadlift"))

CANONICAL_ANCHOR_EXERCISES = (
    ("squat", "ex_barbell_squat", "Squat (Barbell)", "quads"),
    ("bench", "ex_bench_press", "Bench Press (Barbell)", "chest"),
    ("deadlift", "ex_barbell_deadlift", "Deadlift (Barbell)", "posterior"),
    ("overhead_press", "ex_overhead_press", "Overhead Press (Barbell)", "shoulders"),
    ("pull_up", "ex_pull_up", "Pull Up", "back"),
    ("row", "ex_bent_over_row", "Bent Over Row (Barbell)", "back"),
    ("dip", "ex_chest_dip", "Chest Dip", "arms"),
    ("rdl", "ex_romanian_deadlift_bb", "Romanian Deadlift (Barbell)", "posterior"),
)


@lru_cache(maxsize=1)
def load_benchmarks() -> dict[str, Any]:
    return json.loads(DATA_PATH.read_text(encoding="utf-8"))


def normalize_sex(sex: str | None) -> str | None:
    if not sex:
        return None
    s = str(sex).strip().upper()
    if s in ("M", "MALE", "MAN"):
        return "M"
    if s in ("F", "FEMALE", "WOMAN"):
        return "F"
    return None


def age_from_dob(
    dob: date | datetime | str | None, as_of: date | datetime | None = None
) -> int | None:
    if dob is None:
        return None
    if isinstance(dob, datetime):
        born = dob.date()
    elif isinstance(dob, date):
        born = dob
    else:
        try:
            born = date.fromisoformat(str(dob)[:10])
        except ValueError:
            return None
    ref = (
        as_of.date()
        if isinstance(as_of, datetime)
        else (as_of or datetime.now(UTC).date())
    )
    years = ref.year - born.year - ((ref.month, ref.day) < (born.month, born.day))
    return years if 10 <= years <= 110 else None


def strength_age_bracket(age: int | float | None) -> str:
    if age is None:
        return "all"
    if age < 24:
        return "<23"
    if age < 40:
        return "24-39"
    if age < 50:
        return "40-49"
    if age < 60:
        return "50-59"
    return "60+"


def vo2_age_bracket(age: int | float | None) -> str | None:
    if age is None:
        return None
    if age < 30:
        return "20-29"
    if age < 40:
        return "30-39"
    if age < 50:
        return "40-49"
    if age < 60:
        return "50-59"
    if age < 70:
        return "60-69"
    return "70+"


def allometric_score(e1rm_kg: float | None, bw_kg: float | None) -> float | None:
    if e1rm_kg is None or bw_kg is None or e1rm_kg <= 0 or bw_kg <= 0:
        return None
    return float(e1rm_kg) / (float(bw_kg) ** (2.0 / 3.0))


def dots_score(
    total_kg: float | None, bw_kg: float | None, sex: str | None
) -> float | None:
    norm_sex = normalize_sex(sex)
    if (
        norm_sex is None
        or total_kg is None
        or bw_kg is None
        or total_kg <= 0
        or bw_kg <= 0
    ):
        return None
    c = load_benchmarks()["formulas"]["dots"][norm_sex]
    bw = max(float(c["bw_min"]), min(float(c["bw_max"]), float(bw_kg)))
    denom = (
        c["a"] * (bw**4) + c["b"] * (bw**3) + c["c"] * (bw**2) + c["d"] * bw + c["e"]
    )
    return round(float(total_kg) * 500.0 / denom, 2)


def ipf_gl_score(
    total_kg: float | None, bw_kg: float | None, sex: str | None
) -> float | None:
    norm_sex = normalize_sex(sex)
    if (
        norm_sex is None
        or total_kg is None
        or bw_kg is None
        or total_kg <= 0
        or bw_kg <= 0
    ):
        return None
    c = load_benchmarks()["formulas"]["ipf_gl_raw"][norm_sex]
    denom = c["a"] - c["b"] * math.exp(-c["c"] * float(bw_kg))
    return round(float(total_kg) * 100.0 / denom, 2)


def interpolate_percentile(
    value: float, knots: list[float], probs: list[float]
) -> float:
    """Monotone piecewise-linear interpolation bounded strictly in [1.0, 99.0]."""
    if not knots or len(knots) != len(probs):
        return 50.0
    if value <= knots[0]:
        span = max(knots[1] - knots[0], 1e-6)
        slope = (probs[1] - probs[0]) / span
        est = probs[0] - (knots[0] - value) * slope * 0.5
        return round(max(1.0, min(float(probs[0]), est)), 1)
    if value >= knots[-1]:
        span = max(knots[-1] - knots[-2], 1e-6)
        slope = (probs[-1] - probs[-2]) / span
        est = probs[-1] + (value - knots[-1]) * slope * 0.25
        return round(min(99.0, max(float(probs[-1]), est)), 1)
    for i in range(len(knots) - 1):
        lo_k, hi_k = knots[i], knots[i + 1]
        if lo_k <= value <= hi_k:
            if hi_k <= lo_k:
                return round(float(probs[i + 1]), 1)
            frac = (value - lo_k) / (hi_k - lo_k)
            pct = probs[i] + frac * (probs[i + 1] - probs[i])
            return round(max(1.0, min(99.0, pct)), 1)
    return 50.0


def strength_tier(percentile: float | None) -> str | None:
    if percentile is None:
        return None
    if percentile < 20.0:
        return "Untrained"
    if percentile < 45.0:
        return "Novice"
    if percentile < 70.0:
        return "Intermediate"
    if percentile < 90.0:
        return "Advanced"
    return "Elite"


def vo2_tier(percentile: float | None) -> str | None:
    if percentile is None:
        return None
    if percentile < 20.0:
        return "Poor"
    if percentile < 40.0:
        return "Fair"
    if percentile < 60.0:
        return "Good"
    if percentile < 80.0:
        return "Excellent"
    return "Superior"


def _missing_profile_fields(
    sex: str | None, bw_kg: float | None, age: int | float | None
) -> list[str]:
    missing = []
    if normalize_sex(sex) is None:
        missing.append("sex")
    if bw_kg is None or bw_kg <= 0:
        missing.append("bodyweight")
    if age is None:
        missing.append("age")
    return missing


def _quantile_curve(
    anchor: str,
    sex: str,
    age_bracket: str,
    baseline: str,
) -> tuple[list[float], list[float], str, int | None]:
    data = load_benchmarks()
    probs = [float(p) for p in data["quantile_probs"]]
    qkeys = data["quantiles"]

    if baseline == "openpowerlifting" and anchor in OPENPL_ANCHORS:
        bucket = (
            data["openpowerlifting_raw"][sex].get(age_bracket)
            or data["openpowerlifting_raw"][sex]["all"]
        )
        table = bucket.get(anchor) or {}
        if len(table) == len(qkeys):
            n_lifters = bucket.get(
                "n_bench_lifters" if anchor == "bench" else "n_sbd_lifters"
            )
            return (
                [float(table[k]) for k in qkeys],
                probs,
                "openpowerlifting",
                n_lifters,
            )

    effective_baseline = "trained" if baseline == "openpowerlifting" else baseline
    base_knots = data["allometric_norms"][effective_baseline][sex].get(anchor)
    if not base_knots:
        return [], probs, effective_baseline, None
    age_mult = float(data["age_strength_multipliers"].get(age_bracket, 1.0))
    return (
        [round(float(k) * age_mult, 4) for k in base_knots],
        probs,
        effective_baseline,
        None,
    )


def score_lift(
    anchor: str,
    e1rm_kg: float | None,
    bw_kg: float | None,
    sex: str | None,
    *,
    age: int | None = None,
    baseline: str = "trained",
) -> dict[str, Any]:
    """Return percentile, tier, and provenance for a single lift anchor."""
    if baseline not in VALID_BASELINES:
        raise ValueError(f"invalid_baseline:{baseline}")
    missing = _missing_profile_fields(sex, bw_kg, age)
    if missing:
        return {
            "status": "missing_profile",
            "missing_fields": missing,
            "percentile": None,
            "tier": None,
        }
    if e1rm_kg is None or e1rm_kg <= 0:
        return {
            "status": "untested",
            "missing_fields": [],
            "percentile": None,
            "tier": None,
        }
    norm_sex = normalize_sex(sex)
    assert norm_sex is not None
    bracket = strength_age_bracket(age)
    allo = allometric_score(e1rm_kg, bw_kg)
    assert allo is not None
    knots, probs, baseline_used, sample_size = _quantile_curve(
        anchor, norm_sex, bracket, baseline
    )
    if not knots:
        return {
            "status": "unsupported_anchor",
            "missing_fields": [],
            "percentile": None,
            "tier": None,
        }
    pct = interpolate_percentile(allo, knots, probs)
    return {
        "status": "ok",
        "missing_fields": [],
        "anchor": anchor,
        "sex": norm_sex,
        "age_bracket": bracket,
        "baseline_requested": baseline,
        "baseline_used": baseline_used,
        "sample_size": sample_size,
        "allometric_score": round(allo, 3),
        "reference_scores": knots,
        "percentile": pct,
        "tier": strength_tier(pct),
    }


def score_dots(
    squat_kg: float | None,
    bench_kg: float | None,
    deadlift_kg: float | None,
    bw_kg: float | None,
    sex: str | None,
    *,
    age: int | None = None,
) -> dict[str, Any]:
    missing = _missing_profile_fields(sex, bw_kg, age)
    if set(missing) - {"age"}:
        return {
            "status": "missing_profile",
            "missing_fields": missing,
            "dots": None,
            "ipf_gl": None,
            "total_kg": None,
            "openpowerlifting_percentile": None,
            "age_bracket": strength_age_bracket(age),
        }
    if not (squat_kg and bench_kg and deadlift_kg):
        return {
            "status": "incomplete_sbd",
            "missing_fields": [
                name
                for name, val in (
                    ("squat", squat_kg),
                    ("bench", bench_kg),
                    ("deadlift", deadlift_kg),
                )
                if not val
            ],
            "dots": None,
            "ipf_gl": None,
            "total_kg": None,
            "openpowerlifting_percentile": None,
            "age_bracket": strength_age_bracket(age),
        }
    norm_sex = normalize_sex(sex)
    assert norm_sex is not None
    total = round(float(squat_kg) + float(bench_kg) + float(deadlift_kg), 2)
    dots = dots_score(total, bw_kg, norm_sex)
    gl = ipf_gl_score(total, bw_kg, norm_sex)
    bracket = strength_age_bracket(age)
    if missing:
        return {
            "status": "missing_profile",
            "missing_fields": missing,
            "total_kg": total,
            "dots": dots,
            "ipf_gl": gl,
            "openpowerlifting_percentile": None,
            "tier": None,
            "age_bracket": bracket,
        }
    data = load_benchmarks()
    bucket = (
        data["openpowerlifting_raw"][norm_sex].get(bracket)
        or data["openpowerlifting_raw"][norm_sex]["all"]
    )
    probs = [float(p) for p in data["quantile_probs"]]
    knots = [float(bucket["dots"][k]) for k in data["quantiles"]]
    pct = (
        interpolate_percentile(float(dots), knots, probs) if dots is not None else None
    )
    return {
        "status": "ok",
        "missing_fields": [],
        "total_kg": total,
        "dots": dots,
        "ipf_gl": gl,
        "openpowerlifting_percentile": pct,
        "tier": strength_tier(pct),
        "age_bracket": bracket,
        "sample_size": bucket.get("n_sbd_lifters"),
    }


def score_vo2_max(
    vo2_max: float | None,
    sex: str | None,
    age: int | float | None,
) -> dict[str, Any]:
    missing = []
    norm_sex = normalize_sex(sex)
    if norm_sex is None:
        missing.append("sex")
    bracket = vo2_age_bracket(age)
    if bracket is None:
        missing.append("age")
    if vo2_max is None or vo2_max <= 0:
        return {
            "status": "no_data" if not missing else "missing_profile",
            "missing_fields": missing,
            "vo2_max": None,
            "percentile": None,
            "tier": None,
            "age_bracket": bracket,
        }
    if missing:
        return {
            "status": "missing_profile",
            "missing_fields": missing,
            "vo2_max": round(float(vo2_max), 1),
            "percentile": None,
            "tier": None,
            "age_bracket": bracket,
        }
    table = load_benchmarks()["vo2_max"]
    probs = [float(p) for p in table["percentiles"]]
    knots = [float(v) for v in table[norm_sex][bracket]]
    pct = interpolate_percentile(float(vo2_max), knots, probs)
    return {
        "status": "ok",
        "missing_fields": [],
        "vo2_max": round(float(vo2_max), 1),
        "percentile": pct,
        "tier": vo2_tier(pct),
        "age_bracket": bracket,
        "sex": norm_sex,
    }


def evaluate_strength_benchmarks(
    strength_report: dict[str, Any],
    *,
    bw_kg: float | None,
    sex: str | None,
    dob: date | datetime | str | None = None,
    age: int | None = None,
    baseline: str = "trained",
    mode: str = "current",
    as_of: date | datetime | None = None,
) -> dict[str, Any]:
    """Attach benchmark percentiles to lifts, compute DOTS/IPF GL, and score the 6 spider axes."""
    if baseline not in VALID_BASELINES:
        raise ValueError(f"invalid_baseline:{baseline}")
    resolved_age = age if age is not None else age_from_dob(dob, as_of=as_of)
    missing = _missing_profile_fields(sex, bw_kg, resolved_age)
    data = load_benchmarks()
    exercises = strength_report.get("exercises") or {}

    # Score every mapped exercise for both selected (current/peak) and 60d ghost
    axis_current_scores: dict[str, list[tuple[str, float]]] = {a: [] for a in AXES}
    axis_ghost_scores: dict[str, list[tuple[str, float]]] = {a: [] for a in AXES}
    best_by_anchor: dict[str, tuple[float, dict[str, Any]]] = {}

    for ex in exercises.values():
        eid = ex.get("exercise_id")
        if not eid or eid not in EXERCISE_TO_BENCHMARK_ANCHOR:
            continue
        anchor, ratio = EXERCISE_TO_BENCHMARK_ANCHOR[eid]
        sel_e1rm = (
            ex.get("peak_e1rm_kg") if mode == "peak" else ex.get("current_e1rm_kg")
        )
        ghost_e1rm = ex.get("ghost_60d_e1rm_kg")
        equiv_sel = (sel_e1rm / ratio) if (sel_e1rm and ratio > 0) else None
        equiv_ghost = (ghost_e1rm / ratio) if (ghost_e1rm and ratio > 0) else None

        if equiv_sel is not None:
            # Prefer exact 1.0 canonical movement over scaled substitutes when both exist
            prev = best_by_anchor.get(anchor)
            is_canonical = abs(ratio - 1.0) < 1e-6
            if (
                prev is None
                or (is_canonical and not prev[1].get("_canonical"))
                or (
                    is_canonical == bool(prev[1].get("_canonical"))
                    and equiv_sel > prev[0]
                )
            ):
                best_by_anchor[anchor] = (equiv_sel, {**ex, "_canonical": is_canonical})

        if not missing:
            primary_axis = ex.get("primary_axis")
            if primary_axis in axis_current_scores and equiv_sel is not None:
                res = score_lift(
                    anchor, equiv_sel, bw_kg, sex, age=resolved_age, baseline=baseline
                )
                if res.get("percentile") is not None:
                    axis_current_scores[primary_axis].append(
                        (res["baseline_used"], float(res["percentile"]))
                    )
            if primary_axis in axis_ghost_scores and equiv_ghost is not None:
                res_g = score_lift(
                    anchor, equiv_ghost, bw_kg, sex, age=resolved_age, baseline=baseline
                )
                if res_g.get("percentile") is not None:
                    axis_ghost_scores[primary_axis].append(
                        (res_g["baseline_used"], float(res_g["percentile"]))
                    )

    # Build canonical anchor lift benchmark rows
    lift_rows: list[dict[str, Any]] = []
    anchor_percentiles: list[float] = []
    for anchor, canonical_id, label, axis in CANONICAL_ANCHOR_EXERCISES:
        ex = exercises.get(canonical_id)
        if ex is None and anchor in best_by_anchor:
            equiv_val, best_ex = best_by_anchor[anchor]
            ex = best_ex
            selected_kg = round(equiv_val, 2)
            cur_kg = best_ex.get("current_e1rm_kg")
            pk_kg = best_ex.get("peak_e1rm_kg")
            source_title = best_ex.get("title")
            is_estimated_equiv = True
        elif ex is not None:
            cur_kg = ex.get("current_e1rm_kg")
            pk_kg = ex.get("peak_e1rm_kg")
            selected_kg = pk_kg if mode == "peak" else cur_kg
            source_title = ex.get("title")
            is_estimated_equiv = False
        else:
            continue

        scored = score_lift(
            anchor, selected_kg, bw_kg, sex, age=resolved_age, baseline=baseline
        )
        # Lifts without meet data fall back to the trained curve. Averaging those with real
        # meet percentiles would inflate the headline, so only the selected curve counts.
        if (
            scored.get("percentile") is not None
            and scored.get("baseline_used") == baseline
        ):
            anchor_percentiles.append(float(scored["percentile"]))
        lift_rows.append(
            {
                "anchor": anchor,
                "exercise_id": ex.get("exercise_id"),
                "title": source_title or label,
                "axis": axis,
                "estimated_from_variant": is_estimated_equiv,
                "current_e1rm_kg": cur_kg,
                "peak_e1rm_kg": pk_kg,
                "peak_date": ex.get("peak_date"),
                "delta_from_peak_pct": ex.get("delta_from_peak_pct"),
                "selected_e1rm_kg": selected_kg,
                "status": ex.get("status", "untested"),
                "percentile": scored.get("percentile"),
                "tier": scored.get("tier"),
                "baseline_used": scored.get("baseline_used"),
                "sample_size": scored.get("sample_size"),
                "allometric_score": scored.get("allometric_score"),
                "reference_scores": scored.get("reference_scores"),
            }
        )

    # DOTS from squat + bench + deadlift
    sbd_vals = {}
    for lift_key in ("squat", "bench", "deadlift"):
        row = next((r for r in lift_rows if r["anchor"] == lift_key), None)
        sbd_vals[lift_key] = row["selected_e1rm_kg"] if row else None
    dots_res = score_dots(
        sbd_vals["squat"],
        sbd_vals["bench"],
        sbd_vals["deadlift"],
        bw_kg,
        sex,
        age=resolved_age,
    )

    axis_scores = {}
    for axis in AXES:
        # Never compare percentiles from different curves within one axis: use the selected
        # curve when any lift has it, otherwise the fallback, and report which one was used.
        used = {b for b, _ in axis_current_scores[axis] or axis_ghost_scores[axis]}
        axis_baseline = baseline if baseline in used else next(iter(sorted(used)), None)
        cur_vals = [p for b, p in axis_current_scores[axis] if b == axis_baseline]
        gh_vals = [p for b, p in axis_ghost_scores[axis] if b == axis_baseline]
        axis_scores[axis] = {
            "current_strength_score": round(max(cur_vals), 1) if cur_vals else None,
            "ghost_60d_score": round(max(gh_vals), 1) if gh_vals else None,
            "strength_baseline": axis_baseline,
        }

    composite = (
        round(sum(anchor_percentiles) / len(anchor_percentiles), 1)
        if anchor_percentiles
        else None
    )

    return {
        "status": "missing_profile" if missing else ("ok" if lift_rows else "untested"),
        "missing_fields": missing,
        "profile": {
            "sex": normalize_sex(sex),
            "age": resolved_age,
            "age_bracket": strength_age_bracket(resolved_age),
            "bodyweight_kg": round(float(bw_kg), 2) if bw_kg else None,
        },
        "baseline": baseline,
        "mode": mode,
        "composite_percentile": composite,
        "composite_tier": strength_tier(composite),
        "dots": dots_res,
        "lifts": lift_rows,
        "axis_scores": axis_scores,
        "reference_percentiles": data["quantile_probs"],
        "attributions": data["attributions"],
    }
