"""Shortlist exercises from the library under explicit gear and movement constraints.

Hard limits are code: an exercise needs equipment present at the location and
must not match a confirmed `exclude` constraint. Everything else is coaching
judgment: the shortlist is where selection starts, not a fence. A plan may
introduce a new lift by proposing its library entry (see merge_proposed).
There is no weighted score; eligible options are ordered with recently
performed movements first (keep the block stable unless there is a reason to
change), then alphabetically. Constraints are only what the training
environment record states; symptom history is not converted into exclusions here.
"""

import copy

from trainer import exercise_library

# Equipment tags that name a category too broad to assume (every gym has
# different machines). These need the specific exercise id listed at the location.
SPECIFIC_EQUIPMENT_TAGS = {"machine", "other"}
ALWAYS_AVAILABLE = {"bodyweight"}
ACTIONS = {"exclude", "caution"}
MATCH_KEYS = (
    "exercise_ids",
    "movement_patterns",
    "joint_stress_points",
    "equipment",
    "valsalva_risk",
)


class TrainingEnvironmentError(ValueError):
    pass


def validate_environment(env, library):
    """Structural check of the training environment record."""
    if not isinstance(env, dict):
        raise TrainingEnvironmentError("invalid_training_environment")
    locations = env.get("locations")
    if not isinstance(locations, dict) or not locations:
        raise TrainingEnvironmentError("locations_required")
    if env.get("default_location") not in locations:
        raise TrainingEnvironmentError("default_location_unknown")
    for loc_id, loc in locations.items():
        if not isinstance(loc, dict) or not isinstance(loc.get("equipment"), list):
            raise TrainingEnvironmentError(f"invalid_location:{loc_id}")
        unknown = [x for x in loc.get("specific_equipment", []) if x not in library]
        if unknown:
            raise TrainingEnvironmentError(
                f"unknown_specific_equipment:{loc_id}:{','.join(unknown)}"
            )
    ids = set()
    for rule in env.get("constraints", []):
        if not isinstance(rule, dict) or not rule.get("id") or rule["id"] in ids:
            raise TrainingEnvironmentError("constraint_id_required_and_unique")
        ids.add(rule["id"])
        if rule.get("action") not in ACTIONS:
            raise TrainingEnvironmentError(f"invalid_constraint_action:{rule['id']}")
        match = rule.get("match")
        if not isinstance(match, dict) or not match or set(match) - set(MATCH_KEYS):
            raise TrainingEnvironmentError(f"invalid_constraint_match:{rule['id']}")
        if any(not isinstance(v, list) or not v for v in match.values()):
            raise TrainingEnvironmentError(f"invalid_constraint_match:{rule['id']}")
        missing = [x for x in match.get("exercise_ids", []) if x not in library]
        if missing:
            raise TrainingEnvironmentError(
                f"unknown_constraint_exercise:{rule['id']}:{','.join(missing)}"
            )
        for key in ("reason", "source"):
            if not isinstance(rule.get(key), str) or not rule[key].strip():
                raise TrainingEnvironmentError(
                    f"constraint_{key}_required:{rule['id']}"
                )
    return env


def equipment_gap(key, entry, location):
    """None when the location has what the exercise needs, else a reason string."""
    tag = entry.get("equipment")
    if tag in ALWAYS_AVAILABLE:
        return None
    if tag in SPECIFIC_EQUIPMENT_TAGS:
        if key in location.get("specific_equipment", []):
            return None
        return f"{entry.get('hevy_name')} ({tag}) is not listed at this location"
    return (
        None if tag in location.get("equipment", []) else f"no {tag} at this location"
    )


def constraint_hits(key, entry, constraints):
    """Constraints whose match criteria apply to this entry (any criterion matches)."""
    hits = []
    for rule in constraints:
        m = rule["match"]
        if (
            key in m.get("exercise_ids", ())
            or entry.get("movement_pattern") in m.get("movement_patterns", ())
            or set(entry.get("joint_stress_points", ()))
            & set(m.get("joint_stress_points", ()))
            or entry.get("equipment") in m.get("equipment", ())
            or entry.get("valsalva_risk") in m.get("valsalva_risk", ())
        ):
            hits.append(rule)
    return hits


def _card(key, entry):
    return {
        "exercise_id": key,
        "hevy_name": entry["hevy_name"],
        "movement_pattern": entry["movement_pattern"],
        "equipment": entry["equipment"],
        "primary_muscles": entry["primary_muscles"],
        **{f: entry.get(f) for f in exercise_library.CATEGORIES},
    }


def assess(key, entry, env, location_id):
    location = env["locations"][location_id]
    gap = equipment_gap(key, entry, location)
    hits = constraint_hits(key, entry, env.get("constraints", []))
    excluded = [
        {"constraint_id": r["id"], "reason": r["reason"]}
        for r in hits
        if r["action"] == "exclude"
    ]
    cautions = [
        {
            "constraint_id": r["id"],
            "reason": r["reason"],
            **({"cue": r["cue"]} if r.get("cue") else {}),
        }
        for r in hits
        if r["action"] == "caution"
    ]
    return gap, excluded, cautions


def shortlist(
    library,
    env,
    *,
    patterns=(),
    muscles=(),
    modality="strength",
    location=None,
    recent=None,
):
    """Eligible and excluded options for one slot.

    patterns/muscles filter the slot (any-of); recent maps exercise_id -> recent
    session count and marks incumbents.
    """
    location = location or env["default_location"]
    if location not in env["locations"]:
        raise TrainingEnvironmentError("unknown_location")
    recent = recent or {}
    eligible, excluded = [], []
    for key, entry in library.items():
        if modality and entry.get("modality") != modality:
            continue
        if patterns and entry.get("movement_pattern") not in patterns:
            continue
        if muscles and not set(muscles) & set(entry.get("primary_muscles", ())):
            continue
        gap, blocked, cautions = assess(key, entry, env, location)
        if gap or blocked:
            excluded.append(
                {
                    **_card(key, entry),
                    "reasons": ([gap] if gap else []) + [b["reason"] for b in blocked],
                    "constraint_ids": [b["constraint_id"] for b in blocked],
                }
            )
            continue
        eligible.append(
            {
                **_card(key, entry),
                "recent_sessions": recent.get(key, 0),
                "cautions": cautions,
            }
        )
    eligible.sort(key=lambda c: (-c["recent_sessions"], c["hevy_name"]))
    excluded.sort(key=lambda c: c["hevy_name"])
    return {
        "location": location,
        "slot": {
            "patterns": list(patterns),
            "muscles": list(muscles),
            "modality": modality,
        },
        "eligible": eligible,
        "excluded": excluded,
    }


def merge_proposed(library, proposed):
    """Library plus coach-proposed new entries, validated like real ones.

    New lifts are welcome: a plan may introduce one by proposing its entry. It
    gets the same gear/constraint checks, and is added to exercise_taxonomy.json
    when the plan is approved.
    """
    proposed = proposed or {}
    if not isinstance(proposed, dict):
        raise TrainingEnvironmentError("invalid_proposed_entries")
    clash = sorted(set(proposed) & set(library))
    if clash:
        raise TrainingEnvironmentError("proposed_entry_exists:" + ",".join(clash))
    merged = {**library, **copy.deepcopy(proposed)}
    problems = [
        p
        for p in exercise_library.validate(merged)
        if any(key in p for key in proposed)
    ]
    return merged, problems


def check_planned(library, env, sessions, proposed_entries=None):
    """Review explicit planned sessions: unknown titles, missing gear, constraint matches."""
    library, entry_problems = merge_proposed(library, proposed_entries)
    index = exercise_library.name_index(library)
    findings = [
        {"issue": "invalid_proposed_entry", "detail": p} for p in entry_problems
    ]
    for session in sessions:
        location = session.get("location") or env["default_location"]
        if location not in env["locations"]:
            findings.append(
                {
                    "session_id": session.get("id"),
                    "issue": "unknown_location",
                    "location": location,
                }
            )
            continue
        for ex in session.get("exercises", []):
            title = ex.get("exercise_title")
            key = exercise_library.resolve(title, index=index)
            base = {
                "session_id": session.get("id"),
                "exercise_title": title,
                "location": location,
            }
            if not key:
                findings.append(
                    {
                        **base,
                        "issue": "not_in_library",
                        "detail": "Propose a library entry for this lift (--proposed-entries) or use an existing one.",
                    }
                )
                continue
            if key in (proposed_entries or {}):
                findings.append(
                    {
                        **base,
                        "issue": "new_library_entry",
                        "exercise_id": key,
                        "detail": "Add to exercise_taxonomy.json when the plan is approved.",
                    }
                )
            gap, blocked, cautions = assess(key, library[key], env, location)
            if gap:
                findings.append(
                    {**base, "issue": "equipment_unavailable", "detail": gap}
                )
            for b in blocked:
                findings.append({**base, "issue": "excluded_by_constraint", **b})
            for c in cautions:
                findings.append({**base, "issue": "caution", **c})
    blocking = [f for f in findings if f["issue"] not in NON_BLOCKING]
    return {
        "status": "review_required" if blocking else "clear",
        "findings": copy.deepcopy(findings),
    }


NON_BLOCKING = {"caution", "new_library_entry"}
