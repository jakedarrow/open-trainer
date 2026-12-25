#!/usr/bin/env python3
"""Compile compact open-licensed strength & aerobic benchmark quantiles.

Streams an official OpenPowerlifting CC0 bulk CSV archive
(``openpowerlifting-latest.zip``) without unpacking the multi-hundred-MB CSV
to disk, deduplicates each lifter to their best Raw performance per sex and
age bracket, verifies DOTS / IPF GL formulas against actual CSV rows, and
writes ``src/trainer/data/benchmarks_v1.json`` (< 35 KB).

Usage:
    python3 scripts/build_openpowerlifting_quantiles.py \\
        --zip /path/to/openpowerlifting-latest.zip \\
        --out src/trainer/data/benchmarks_v1.json
"""

from __future__ import annotations

import argparse
import csv
from datetime import datetime, timezone
import io
import json
import math
from pathlib import Path
import zipfile

QUANTILE_PROBS = (0.05, 0.10, 0.25, 0.50, 0.75, 0.90, 0.95, 0.99)
QUANTILE_KEYS = ("p05", "p10", "p25", "p50", "p75", "p90", "p95", "p99")
AGE_BRACKETS = ("<23", "24-39", "40-49", "50-59", "60+", "all")

DOTS_COEFFS = {
    "M": {
        "a": -0.0000010930,
        "b": 0.0007391293,
        "c": -0.1918759221,
        "d": 24.0900756,
        "e": -307.75076,
        "bw_min": 40.0,
        "bw_max": 210.0,
    },
    "F": {
        "a": -0.0000010706,
        "b": 0.0005158568,
        "c": -0.1126655495,
        "d": 13.6175032,
        "e": -57.96288,
        "bw_min": 40.0,
        "bw_max": 150.0,
    },
}

IPF_GL_RAW_COEFFS = {
    "M": {"a": 1199.72839, "b": 1025.18162, "c": 0.00921},
    "F": {"a": 610.32796, "b": 1045.59282, "c": 0.03048},
}

# ESTIMATES, not published data: hand-set 1RM_kg / BW_kg^(2/3) curves for the
# general adult population and recreationally trained gym lifters (24-39 reference age bracket; scaled for
# older/junior brackets via the estimated multipliers below).
# Reference anchor at 80 kg male (BW^(2/3) = 18.566):
#   score 5.5 -> ~102 kg (225 lb), score 7.5 -> ~139 kg (307 lb)
# Reference anchor at 65 kg female (BW^(2/3) = 16.166):
#   score 3.0 -> ~48.5 kg (107 lb), score 5.0 -> ~81 kg (178 lb)
ALLOMETRIC_NORMS = {
    "general_pop": {
        "M": {
            "squat": [2.2, 2.7, 3.4, 4.3, 5.2, 6.2, 7.0, 8.2],
            "bench": [1.8, 2.2, 2.8, 3.5, 4.3, 5.2, 5.9, 7.0],
            "deadlift": [2.7, 3.3, 4.2, 5.2, 6.3, 7.5, 8.4, 9.8],
            "overhead_press": [1.1, 1.4, 1.8, 2.3, 2.9, 3.5, 4.0, 4.8],
            "pull_up": [3.0, 3.5, 4.2, 4.9, 5.6, 6.4, 7.0, 8.0],
            "row": [1.6, 2.0, 2.5, 3.2, 3.9, 4.7, 5.3, 6.3],
            "dip": [3.1, 3.6, 4.3, 5.1, 5.9, 6.8, 7.5, 8.6],
            "curl": [0.7, 0.9, 1.2, 1.5, 1.9, 2.4, 2.8, 3.4],
            "rdl": [2.1, 2.6, 3.3, 4.1, 5.0, 6.0, 6.7, 7.9],
        },
        "F": {
            "squat": [1.5, 1.9, 2.4, 3.1, 3.8, 4.7, 5.4, 6.5],
            "bench": [0.9, 1.1, 1.5, 2.0, 2.6, 3.3, 3.9, 4.8],
            "deadlift": [1.9, 2.4, 3.1, 3.9, 4.8, 5.8, 6.6, 7.9],
            "overhead_press": [0.6, 0.8, 1.0, 1.4, 1.8, 2.3, 2.7, 3.4],
            "pull_up": [1.8, 2.3, 2.9, 3.6, 4.3, 5.0, 5.6, 6.5],
            "row": [1.0, 1.2, 1.6, 2.1, 2.7, 3.4, 3.9, 4.8],
            "dip": [1.9, 2.4, 3.0, 3.8, 4.5, 5.3, 6.0, 7.0],
            "curl": [0.4, 0.5, 0.7, 0.9, 1.2, 1.6, 1.9, 2.4],
            "rdl": [1.5, 1.9, 2.5, 3.1, 3.9, 4.7, 5.3, 6.4],
        },
    },
    "trained": {
        "M": {
            "squat": [4.2, 4.8, 5.7, 6.8, 8.0, 9.2, 10.1, 11.6],
            "bench": [3.2, 3.7, 4.4, 5.3, 6.3, 7.3, 8.1, 9.4],
            "deadlift": [5.1, 5.8, 6.9, 8.2, 9.6, 11.0, 12.1, 13.8],
            "overhead_press": [2.0, 2.4, 2.9, 3.5, 4.2, 5.0, 5.5, 6.5],
            "pull_up": [4.4, 4.9, 5.6, 6.4, 7.3, 8.3, 9.0, 10.3],
            "row": [2.8, 3.3, 4.0, 4.8, 5.7, 6.6, 7.3, 8.5],
            "dip": [4.6, 5.2, 6.0, 6.9, 7.9, 9.0, 9.8, 11.2],
            "curl": [1.4, 1.7, 2.1, 2.6, 3.2, 3.8, 4.3, 5.1],
            "rdl": [3.9, 4.5, 5.4, 6.4, 7.5, 8.7, 9.5, 10.9],
        },
        "F": {
            "squat": [2.8, 3.3, 4.1, 5.0, 6.0, 7.1, 7.9, 9.3],
            "bench": [1.7, 2.1, 2.6, 3.3, 4.1, 5.0, 5.6, 6.7],
            "deadlift": [3.5, 4.1, 5.0, 6.1, 7.3, 8.6, 9.5, 11.1],
            "overhead_press": [1.1, 1.4, 1.8, 2.3, 2.9, 3.5, 4.0, 4.8],
            "pull_up": [3.1, 3.6, 4.2, 4.9, 5.7, 6.5, 7.1, 8.2],
            "row": [1.8, 2.2, 2.7, 3.4, 4.2, 5.0, 5.6, 6.6],
            "dip": [3.2, 3.7, 4.4, 5.2, 6.0, 6.9, 7.6, 8.8],
            "curl": [0.8, 1.0, 1.3, 1.7, 2.1, 2.6, 3.0, 3.6],
            "rdl": [2.7, 3.2, 4.0, 4.8, 5.8, 6.8, 7.5, 8.8],
        },
    },
}

AGE_STRENGTH_MULTIPLIERS = {
    "<23": 0.96,
    "24-39": 1.00,
    "40-49": 0.93,
    "50-59": 0.84,
    "60+": 0.72,
    "all": 0.98,
}

# Measured treadmill VO2max percentiles (mL/kg/min), transcribed from Table 3
# ("Men/Women from FRIEND") of Kaminsky LA et al., Mayo Clin Proc.
# 2015;90(11):1515-1523, doi:10.1016/j.mayocp.2015.07.026 (PMC4919021).
# The oldest published group is 70-79; ages 80+ reuse it.
VO2_MAX_PERCENTILES = {
    "percentiles": [5, 10, 25, 50, 75, 90, 95],
    "M": {
        "20-29": [29.0, 32.1, 40.1, 48.0, 55.2, 61.8, 66.3],
        "30-39": [27.2, 30.2, 35.9, 42.4, 49.2, 56.5, 59.8],
        "40-49": [24.2, 26.8, 31.9, 37.8, 45.0, 52.1, 55.6],
        "50-59": [20.9, 22.8, 27.1, 32.6, 39.7, 45.6, 50.7],
        "60-69": [17.4, 19.8, 23.7, 28.2, 34.5, 40.3, 43.0],
        "70+": [16.3, 17.1, 20.4, 24.4, 30.4, 36.6, 39.7],
    },
    "F": {
        "20-29": [21.7, 23.9, 30.5, 37.6, 44.7, 51.3, 56.0],
        "30-39": [19.0, 20.9, 25.3, 30.2, 36.1, 41.4, 45.8],
        "40-49": [17.0, 18.8, 22.1, 26.7, 32.4, 38.4, 41.7],
        "50-59": [16.0, 17.3, 19.9, 23.4, 27.6, 32.0, 35.9],
        "60-69": [13.4, 14.6, 17.2, 20.0, 23.8, 27.0, 29.4],
        "70+": [13.1, 13.6, 15.6, 18.3, 20.8, 23.1, 24.1],
    },
}

# Where each number comes from, served to the app verbatim. ``kind`` is one of
# "dataset" (computed from open data), "published" (copied from a paper), or
# "estimate" (set by OpenTrainer, with no external dataset behind it).
VO2_ATTRIBUTION = {
    "kind": "published",
    "citation": "Kaminsky LA, et al. Reference Standards for Cardiorespiratory Fitness Measured With Cardiopulmonary Exercise Testing: Data From the Fitness Registry and the Importance of Exercise National Database. Mayo Clin Proc. 2015;90(11):1515-1523. Table 3.",
    "url": "https://doi.org/10.1016/j.mayocp.2015.07.026",
}
SCALING_ATTRIBUTION = {
    "kind": "published",
    "citation": "Jaric S. Muscle strength testing: use of normalisation for body size. Sports Med. 2002;32(10):615-631.",
    "url": "https://pubmed.ncbi.nlm.nih.gov/12141882/",
}
NORMS_ATTRIBUTION = {
    "kind": "estimate",
    "citation": "OpenTrainer estimates. The General Pop and Trained curves, and their age adjustments, were set by hand and are not drawn from a published dataset.",
}


def compute_dots(total_kg: float, bw_kg: float, sex: str) -> float:
    c = DOTS_COEFFS[sex]
    bw = max(c["bw_min"], min(c["bw_max"], bw_kg))
    denom = (
        c["a"] * (bw**4) + c["b"] * (bw**3) + c["c"] * (bw**2) + c["d"] * bw + c["e"]
    )
    return total_kg * 500.0 / denom


def compute_ipf_gl(total_kg: float, bw_kg: float, sex: str) -> float:
    c = IPF_GL_RAW_COEFFS[sex]
    denom = c["a"] - c["b"] * math.exp(-c["c"] * bw_kg)
    return total_kg * 100.0 / denom


def age_to_bracket(age_str: str) -> str | None:
    if not age_str:
        return None
    try:
        age = float(age_str)
    except ValueError:
        return None
    if age < 13 or age > 100:
        return None
    if age < 24:
        return "<23"
    if age < 40:
        return "24-39"
    if age < 50:
        return "40-49"
    if age < 60:
        return "50-59"
    return "60+"


def parse_pos_float(val: str) -> float | None:
    if not val:
        return None
    try:
        f = float(val)
    except ValueError:
        return None
    return f if f > 0 and math.isfinite(f) else None


def quantiles_from_values(values: list[float]) -> dict[str, float]:
    if not values:
        return {}
    s = sorted(values)
    n = len(s)
    out = {}
    for key, p in zip(QUANTILE_KEYS, QUANTILE_PROBS, strict=True):
        idx = p * (n - 1)
        lo = int(math.floor(idx))
        hi = min(n - 1, lo + 1)
        frac = idx - lo
        v = s[lo] + frac * (s[hi] - s[lo])
        out[key] = round(v, 3)
    return out


def compile_openpowerlifting(zip_path: Path) -> tuple[dict, dict]:
    # Deduplicate to each lifter's best metric per (sex, bracket)
    # Structure: best[sex][bracket][metric][lifter_name] = max_value
    best: dict[str, dict[str, dict[str, dict[str, float]]]] = {
        sex: {
            br: {"dots": {}, "squat": {}, "bench": {}, "deadlift": {}}
            for br in AGE_BRACKETS
        }
        for sex in ("M", "F")
    }
    raw_rows_scanned = 0
    total_rows_scanned = 0
    dots_errors: list[float] = []
    gl_errors: list[float] = []
    csv_snapshot_name = ""

    with zipfile.ZipFile(zip_path) as zf:
        csv_name = next(n for n in zf.namelist() if n.endswith(".csv"))
        csv_snapshot_name = Path(csv_name).name
        with zf.open(csv_name) as raw_f:
            reader = csv.DictReader(
                io.TextIOWrapper(raw_f, encoding="utf-8", errors="replace")
            )
            for row in reader:
                total_rows_scanned += 1
                if row.get("Equipment") != "Raw":
                    continue
                sex = row.get("Sex")
                if sex not in ("M", "F"):
                    continue
                bw = parse_pos_float(row.get("BodyweightKg", ""))
                if bw is None or bw < 35.0 or bw > 250.0:
                    continue
                name = (row.get("Name") or "").strip()
                if not name:
                    continue

                raw_rows_scanned += 1
                bw_scale = bw ** (2.0 / 3.0)
                bracket = age_to_bracket(row.get("Age", ""))
                targets = ("all", bracket) if bracket else ("all",)

                event = row.get("Event", "")
                dots = parse_pos_float(row.get("Dots", ""))
                total_kg = parse_pos_float(row.get("TotalKg", ""))
                gl = parse_pos_float(row.get("Goodlift", ""))

                # Spot-check our DOTS and IPF GL formulas against actual CSV rows
                if event == "SBD" and total_kg and dots and len(dots_errors) < 500:
                    calc_dots = compute_dots(total_kg, bw, sex)
                    dots_errors.append(abs(calc_dots - dots))
                if event == "SBD" and total_kg and gl and len(gl_errors) < 500:
                    calc_gl = compute_ipf_gl(total_kg, bw, sex)
                    gl_errors.append(abs(calc_gl - gl))

                sq = parse_pos_float(row.get("Best3SquatKg", ""))
                bp = parse_pos_float(row.get("Best3BenchKg", ""))
                dl = parse_pos_float(row.get("Best3DeadliftKg", ""))

                for br in targets:
                    bucket = best[sex][br]
                    if event == "SBD" and dots is not None:
                        prev = bucket["dots"].get(name)
                        if prev is None or dots > prev:
                            bucket["dots"][name] = dots
                    if sq is not None:
                        val = sq / bw_scale
                        prev = bucket["squat"].get(name)
                        if prev is None or val > prev:
                            bucket["squat"][name] = val
                    if bp is not None:
                        val = bp / bw_scale
                        prev = bucket["bench"].get(name)
                        if prev is None or val > prev:
                            bucket["bench"][name] = val
                    if dl is not None:
                        val = dl / bw_scale
                        prev = bucket["deadlift"].get(name)
                        if prev is None or val > prev:
                            bucket["deadlift"][name] = val

    compiled: dict[str, dict] = {"M": {}, "F": {}}
    for sex in ("M", "F"):
        for br in AGE_BRACKETS:
            bucket = best[sex][br]
            compiled[sex][br] = {
                "n_sbd_lifters": len(bucket["dots"]),
                "n_bench_lifters": len(bucket["bench"]),
                "dots": quantiles_from_values(list(bucket["dots"].values())),
                "squat": quantiles_from_values(list(bucket["squat"].values())),
                "bench": quantiles_from_values(list(bucket["bench"].values())),
                "deadlift": quantiles_from_values(list(bucket["deadlift"].values())),
            }

    stats = {
        "csv_snapshot": csv_snapshot_name,
        "total_rows_scanned": total_rows_scanned,
        "raw_rows_scanned": raw_rows_scanned,
        "formula_max_dots_diff": round(max(dots_errors), 4) if dots_errors else None,
        "formula_max_ipf_gl_diff": round(max(gl_errors), 4) if gl_errors else None,
    }
    return compiled, stats


def build_benchmarks_payload(zip_path: Path) -> dict:
    openpl, stats = compile_openpowerlifting(zip_path)
    return {
        "schema_version": 1,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "quantiles": list(QUANTILE_KEYS),
        "quantile_probs": [int(p * 100) for p in QUANTILE_PROBS],
        "attributions": {
            "openpowerlifting": {
                "kind": "dataset",
                "license": "CC0-1.0 (Public Domain)",
                "citation": "This feature uses data from the OpenPowerlifting project, https://www.openpowerlifting.org",
                "url": "https://www.openpowerlifting.org",
                "snapshot": stats["csv_snapshot"],
                "raw_rows_scanned": stats["raw_rows_scanned"],
                "total_rows_scanned": stats["total_rows_scanned"],
                "deduplication": "best_raw_performance_per_lifter_per_sex_and_age_bracket",
            },
            "vo2_max": VO2_ATTRIBUTION,
            "allometric_scaling": SCALING_ATTRIBUTION,
            "allometric_norms": NORMS_ATTRIBUTION,
        },
        "formulas": {
            "dots": DOTS_COEFFS,
            "ipf_gl_raw": IPF_GL_RAW_COEFFS,
        },
        "age_strength_multipliers": AGE_STRENGTH_MULTIPLIERS,
        "openpowerlifting_raw": openpl,
        "allometric_norms": ALLOMETRIC_NORMS,
        "vo2_max": VO2_MAX_PERCENTILES,
        "verification": {
            "formula_max_dots_diff": stats["formula_max_dots_diff"],
            "formula_max_ipf_gl_diff": stats["formula_max_ipf_gl_diff"],
        },
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--zip", type=Path, required=True, help="Path to openpowerlifting-latest.zip"
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=Path("src/trainer/data/benchmarks_v1.json"),
        help="Destination JSON path",
    )
    args = parser.parse_args()
    payload = build_benchmarks_payload(args.zip)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(payload, indent=2, sort_keys=False) + "\n"
    args.out.write_text(raw, encoding="utf-8")
    size_kb = len(raw.encode("utf-8")) / 1024.0
    print(f"Wrote {args.out} ({size_kb:.1f} KB)")
    print("Snapshot:", payload["attributions"]["openpowerlifting"]["snapshot"])
    print(
        "Total rows:", payload["attributions"]["openpowerlifting"]["total_rows_scanned"]
    )
    print(
        "Raw M/F rows:", payload["attributions"]["openpowerlifting"]["raw_rows_scanned"]
    )
    print("Formula verification:", payload["verification"])
    print(
        "Sample M 24-39:",
        json.dumps(payload["openpowerlifting_raw"]["M"]["24-39"], indent=2),
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
