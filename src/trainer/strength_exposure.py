"""Describe actual/proposed strength exposure; session titles never classify sets.

Counts are descriptive. The 48-hour window prompts review; it is not a required
rest interval, tissue-load estimate, injury prediction, or automatic deload rule.
"""

import copy
from datetime import timedelta
import json
from pathlib import Path

from trainer import exercise_library
from trainer.workout_history import timestamp

PRESS_PATTERNS = {"horizontal_push", "vertical_push", "incline_push", "dip"}
ELBOW_EXTENSION_PATTERNS = PRESS_PATTERNS | {"elbow_extension_isolation"}
# Lower-body groups over the library's movement patterns: descriptive buckets so
# leg training load is visible. They never change the upper-body pressing outputs.
LOWER_BODY_GROUPS = {
    "knee_dominant": {
        "bilateral_knee_dominant",
        "single_leg_knee_dominant",
        "knee_extension_isolation",
        "knee_prehab_isometric",
    },
    "hip_dominant": {
        "hip_hinge",
        "hip_extension_bridge",
        "knee_flexion_isolation",
        "posterior_chain_endurance",
    },
    "calf_ankle": {"ankle_plantarflexion", "ankle_prehab"},
    "lower_body_conditioning": {"locomotion_conditioning"},
}
LOWER_BODY_PATTERNS = set().union(*LOWER_BODY_GROUPS.values())


def classification_index(taxonomy):
    """The consolidated library resolver (exercise_library.resolve), not a separate mapping."""
    return {"library": taxonomy, "names": exercise_library.name_index(taxonomy)}


def classify(title, index):
    key = exercise_library.resolve(title, index=index["names"])
    return index["library"][key].get("movement_pattern") if key else None


def lower_body_group(pattern):
    return next(
        (g for g, patterns in LOWER_BODY_GROUPS.items() if pattern in patterns), None
    )


def validate_planned_sessions(document, now):
    """Explicit proposed sets/times, not a prose parser or a completed workout."""
    if not isinstance(document, list) or len(document) > 14:
        raise ValueError("invalid_planned_strength")
    result = []
    ids = set()
    for row in document:
        if (
            not isinstance(row, dict)
            or not {"id", "start_time", "end_time", "exercises"} <= row.keys()
        ):
            raise ValueError("invalid_planned_strength")
        identity = row["id"]
        if not isinstance(identity, str) or not identity or identity in ids:
            raise ValueError("duplicate_planned_strength_id")
        ids.add(identity)
        start = timestamp(row["start_time"])
        end = timestamp(row["end_time"])
        if start < now or end <= start or end - start > timedelta(hours=6):
            raise ValueError("invalid_planned_strength_time")
        if (
            not isinstance(row["exercises"], list)
            or not 1 <= len(row["exercises"]) <= 30
        ):
            raise ValueError("invalid_planned_strength_exercises")
        sets = []
        for ei, ex in enumerate(row["exercises"]):
            if (
                not isinstance(ex.get("exercise_title"), str)
                or not ex["exercise_title"].strip()
            ):
                raise ValueError("planned_exercise_title_required")
            if not isinstance(ex.get("sets"), list) or not 1 <= len(ex["sets"]) <= 20:
                raise ValueError("planned_sets_required")
            for si, s in enumerate(ex["sets"]):
                if not isinstance(s, dict):
                    raise ValueError("invalid_planned_set")
                sets.append(
                    {
                        "external_id": f"{identity}:{ei}:{si}",
                        "exercise_title": ex["exercise_title"],
                        "set_type": s.get("set_type", "normal"),
                        "reps": s.get("reps"),
                        "weight_kg": s.get("weight_kg"),
                        "rpe": s.get("rpe"),
                        "source": "planned",
                    }
                )
        result.append(
            {
                "id": "planned:" + identity,
                "evidence_ref": "planned_strength:" + identity,
                "source": "planned",
                "kind": "lift",
                "start_time": start.isoformat(),
                "end_time": end.isoformat(),
                "notes": row.get("title", "Proposed strength session"),
                "sets": sets,
                "sources": [],
            }
        )
    return result


def summarize_session(workout, index):
    groups = {}
    seen = set()
    for s in workout.get("sets", []):
        if str(s.get("set_type", "normal")).lower() == "warmup":
            continue
        identity = s.get("external_id")
        if identity and identity in seen:
            continue
        if identity:
            seen.add(identity)
        title = s.get("exercise_title") or "Untitled exercise"
        group = groups.setdefault(
            title,
            {
                "exercise_title": title,
                "movement_pattern": classify(title, index),
                "working_sets": [],
            },
        )
        group["working_sets"].append(
            {
                k: s.get(k)
                for k in ("external_id", "reps", "weight_kg", "rpe", "set_type")
            }
        )
    exercises = []
    for item in groups.values():
        item["set_count"] = len(item["working_sets"])
        exercises.append(item)
    pressing = [e for e in exercises if e["movement_pattern"] in PRESS_PATTERNS]
    extension = [
        e for e in exercises if e["movement_pattern"] in ELBOW_EXTENSION_PATTERNS
    ]
    return {
        "id": workout["id"],
        "evidence_ref": workout["evidence_ref"],
        "source": workout["source"],
        "start_time": workout["start_time"],
        "end_time": workout["end_time"],
        "session_title": workout.get("notes"),
        "exercises": exercises,
        "pressing_sets": sum(e["set_count"] for e in pressing),
        "direct_triceps_sets": sum(
            e["set_count"]
            for e in exercises
            if e["movement_pattern"] == "elbow_extension_isolation"
        ),
        "pressing_and_direct_triceps_sets": sum(e["set_count"] for e in extension),
        "exposure_exercises": [
            {
                "exercise_title": e["exercise_title"],
                "set_count": e["set_count"],
                "movement_pattern": e["movement_pattern"],
            }
            for e in extension
        ],
        "lower_body_sets": {
            g: sum(
                e["set_count"]
                for e in exercises
                if lower_body_group(e["movement_pattern"]) == g
            )
            for g in LOWER_BODY_GROUPS
        },
        "lower_body_exercises": [
            {
                "exercise_title": e["exercise_title"],
                "set_count": e["set_count"],
                "movement_pattern": e["movement_pattern"],
                "group": lower_body_group(e["movement_pattern"]),
            }
            for e in exercises
            if e["movement_pattern"] in LOWER_BODY_PATTERNS
        ],
        "unmapped_exercises": [
            e["exercise_title"] for e in exercises if e["movement_pattern"] is None
        ],
        "missing_set_detail": not bool(exercises),
        "effort_unknown": any(
            s.get("rpe") is None for e in extension for s in e["working_sets"]
        ),
    }


def analyze_strength_exposure(
    workouts, now, *, planned=(), taxonomy=None, review_window_hours=48
):
    if now.tzinfo is None:
        raise ValueError("aware_exposure_time_required")
    if taxonomy is None:
        taxonomy = json.loads(
            (Path(__file__).parent / "data" / "exercise_taxonomy.json").read_text()
        )
    index = classification_index(taxonomy)
    # group_workouts supplies Hevy-authoritative sets and source aliases. Apple-only
    # lifts are retained as missing evidence, never counted as no pressing.
    actual = [
        w
        for w in workouts
        if w.get("kind") == "lift" and timestamp(w["end_time"]) <= now
    ]
    proposed = validate_planned_sessions(list(planned), now)
    sessions = [summarize_session(w, index) for w in actual + proposed]
    sessions.sort(key=lambda s: timestamp(s["start_time"]))
    pairs = []
    for i, earlier in enumerate(sessions):
        if not earlier["pressing_and_direct_triceps_sets"]:
            continue
        for later in sessions[i + 1 :]:
            if not later["pressing_and_direct_triceps_sets"]:
                continue
            gap = (
                timestamp(later["start_time"]) - timestamp(earlier["end_time"])
            ).total_seconds() / 3600
            if 0 <= gap < review_window_hours:
                pairs.append(
                    {
                        "earlier_ref": earlier["evidence_ref"],
                        "later_ref": later["evidence_ref"],
                        "gap_hours": round(gap, 2),
                        "earlier_sets": earlier["pressing_and_direct_triceps_sets"],
                        "later_sets": later["pressing_and_direct_triceps_sets"],
                        "earlier_exercises": copy.deepcopy(
                            earlier["exposure_exercises"]
                        ),
                        "earlier_set_evidence": [
                            copy.deepcopy(e)
                            for e in earlier["exercises"]
                            if e["movement_pattern"] in ELBOW_EXTENSION_PATTERNS
                        ],
                        "later_set_evidence": [
                            copy.deepcopy(e)
                            for e in later["exercises"]
                            if e["movement_pattern"] in ELBOW_EXTENSION_PATTERNS
                        ],
                        "later_exercises": copy.deepcopy(later["exposure_exercises"]),
                        "includes_proposed_session": earlier["source"] == "planned"
                        or later["source"] == "planned",
                        "decision_required": "Review symptoms, effort, actual exercise overlap and intended dose; counts alone do not establish unsafe training.",
                    }
                )
    recent = [
        s
        for s in sessions
        if s["source"] != "planned"
        and now - timedelta(days=7) <= timestamp(s["start_time"]) <= now
    ]
    return {
        "version": 1,
        "basis": "exercise_level_working_sets",
        "review_window_hours": review_window_hours,
        "sessions": sessions,
        "overlap_reviews": pairs,
        "recent_7_days": {
            "pressing_sets": sum(s["pressing_sets"] for s in recent),
            "direct_triceps_sets": sum(s["direct_triceps_sets"] for s in recent),
            "sessions_with_pressing": sum(s["pressing_sets"] > 0 for s in recent),
            "lower_body_sets": {
                g: sum(s["lower_body_sets"][g] for s in recent)
                for g in LOWER_BODY_GROUPS
            },
            "sessions_with_lower_body": sum(
                any(s["lower_body_sets"].values()) for s in recent
            ),
        },
        "unmapped": [
            {"session_ref": s["evidence_ref"], "exercises": s["unmapped_exercises"]}
            for s in sessions
            if s["unmapped_exercises"]
        ],
        "missing_details": [
            s["evidence_ref"] for s in sessions if s["missing_set_detail"]
        ],
        "limitations": [
            "Session titles do not classify exercise exposure.",
            "Unknown exercises or missing lifting sets require review; absence of a classified press is not proof of rest.",
            "Working-set counts are not tendon force, bench-equivalent volume, or an injury-risk score.",
            "Lower-body groups count working sets by library movement pattern; they are not a leg-fatigue or run-readiness score.",
            "The review window is a configurable prompt, not a medically required recovery interval.",
            "No prescription is changed automatically.",
        ],
    }
