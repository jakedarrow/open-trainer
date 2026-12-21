"""The single exercise library: name resolution and integrity checks.

exercise_taxonomy.json is the only list of exercises. Every consumer resolves a
logged or programmed title through `resolve`, which matches the entry's
hevy_name or one of its aliases exactly (ignoring case, punctuation and word
order). Aliases are naming variants of the same exercise on the same equipment;
a machine press never silently becomes a barbell press.

The categorical fields (resistance_profile, stability, systemic_fatigue,
skill_demand) are coarse coaching labels, not measurements. See
docs/EXERCISE_LIBRARY.md.
"""

import json
import re
from collections import defaultdict
from pathlib import Path

DATA_DIR = Path(__file__).resolve().parent / "data"
LIBRARY_PATH = DATA_DIR / "exercise_taxonomy.json"
# Built-in Hevy exercise titles, recorded by `trainer check-hevy-names --record`.
HEVY_TITLES_PATH = DATA_DIR / "hevy_exercise_titles.json"

MODALITIES = {"strength", "prehab", "mobility", "conditioning"}
CATEGORIES = {
    "resistance_profile": {"lengthened", "mid", "shortened", "even"},
    "stability": {"machine", "supported", "free"},
    "systemic_fatigue": {"low", "moderate", "high"},
    "skill_demand": {"low", "moderate", "high"},
}
REQUIRED = (
    "hevy_name",
    "aliases",
    "modality",
    "movement_pattern",
    "primary_muscles",
    "joint_stress_points",
    "equipment",
    "valsalva_risk",
    "high_intra_thoracic_pressure",
    "vocal_safety_cue",
    "biomechanical_vectors",
)
SWAP_TIERS = ("tier_3_swap", "tier_4_swap")


def exercise_name(value):
    """Normalized identity of a title: lowercase alphanumeric tokens, order-free."""
    return tuple(sorted(re.findall(r"[a-z0-9]+", str(value).casefold())))


def unmatched_in_hevy(library, titles, *, built_in_only=False):
    """Entries whose hevy_name matches no Hevy title, or several.

    Cardio can go in a routine, but Hevy has no exercise for some of it (a tempo
    run, basketball), so a missing title there is not a problem to fix. When
    checking offline against the shipped built-in catalog (`built_in_only=True`),
    entries marked `hevy_custom` are also skipped because they rely on custom
    templates in the athlete's Hevy account.
    """
    counts = defaultdict(int)
    for title in titles:
        counts[exercise_name(title)] += 1
    problems = []
    for key, entry in sorted(library.items()):
        n = counts[exercise_name(entry["hevy_name"])]
        skip_missing = entry["modality"] == "conditioning" or (
            built_in_only and entry.get("hevy_custom")
        )
        if n > 1 or (n == 0 and not skip_missing):
            problems.append(
                (key, entry["hevy_name"], "missing" if not n else "ambiguous")
            )
    return problems


def load(path=None):
    return json.loads(Path(path or LIBRARY_PATH).read_text(encoding="utf-8"))


def titles(entry):
    """Every title that identifies this entry."""
    names = [entry.get("hevy_name"), entry.get("name"), *entry.get("aliases", ())]
    return [n for n in names if n]


def name_index(library):
    """normalized title -> set of entry ids (more than one id means ambiguous)."""
    index = defaultdict(set)
    for key, entry in library.items():
        for title in titles(entry):
            index[exercise_name(title)].add(key)
    return index


def resolve(title, library=None, index=None):
    """Return the single entry id whose title matches exactly, else None."""
    if index is None:
        index = name_index(load() if library is None else library)
    matches = index.get(exercise_name(title), set())
    return next(iter(matches)) if len(matches) == 1 else None


def validate(library):
    """Return a list of integrity problems; empty means the library is consistent."""
    problems = []
    for key, entry in library.items():
        if not key.startswith("ex_"):
            problems.append(f"{key}: id must start with ex_")
        missing = [f for f in REQUIRED if f not in entry]
        if missing:
            problems.append(f"{key}: missing {', '.join(missing)}")
        modality = entry.get("modality")
        if modality not in MODALITIES:
            problems.append(f"{key}: unknown modality {modality!r}")
        if modality != "conditioning":
            for field, allowed in CATEGORIES.items():
                if entry.get(field) not in allowed:
                    problems.append(f"{key}: {field} must be one of {sorted(allowed)}")
        if entry.get("high_intra_thoracic_pressure") != (
            entry.get("valsalva_risk") == "high"
        ):
            problems.append(
                f"{key}: high_intra_thoracic_pressure disagrees with valsalva_risk"
            )
        for tier in SWAP_TIERS:
            swap = entry.get("tier_actions", {}).get(tier)
            if swap and swap.get("exercise_id") not in library:
                problems.append(
                    f"{key}: {tier} points to missing {swap.get('exercise_id')}"
                )
    for name, keys in name_index(library).items():
        if len(keys) > 1:
            problems.append(f"title {' '.join(name)!r} is claimed by {sorted(keys)}")
    return problems
