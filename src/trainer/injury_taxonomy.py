"""Canonical injury region vocabulary.

The region keys, names and aliases post_workout_review uses to turn a tracked
concern's region (injury_phases_v1) into the body part a check-in names.
Keys follow the old `injury_contraindications.json` v2 schema (now in legacy/).
"""

from typing import Dict, Optional


# ---------------------------------------------------------------------------
# Canonical Regions
# ---------------------------------------------------------------------------

ARTICULAR_JOINTS: Dict[str, str] = {
    "lumbar_spine": "Lumbar Spine / Lower Back",
    "thoracic_spine": "Thoracic Spine / Upper Back",
    "cervical_spine": "Cervical Spine / Neck",
    "shoulder_glenohumeral": "Shoulder (Glenohumeral)",
    "knee_patellofemoral": "Knee (Patellofemoral)",
    "hip_femoroacetabular": "Hip (Femoroacetabular)",
    "elbow_joint": "Elbow Joint",
    "wrist_joint": "Wrist Joint",
    "ankle_joint": "Ankle Joint",
}

CONTRACTILE_MUSCLES: Dict[str, str] = {
    "hamstrings": "Hamstrings",
    "quadriceps": "Quadriceps",
    "pectorals": "Pectorals",
    "calves_achilles": "Calves / Achilles Complex",
    "trapezius_rhomboids": "Trapezius / Rhomboids",
}

CANONICAL_REGIONS: Dict[str, str] = {**ARTICULAR_JOINTS, **CONTRACTILE_MUSCLES}


# ---------------------------------------------------------------------------
# Region Alias Mapping
# ---------------------------------------------------------------------------

# Normalized text fragment or token -> canonical region key
REGION_ALIASES: Dict[str, str] = {
    # Shoulder
    "shoulder": "shoulder_glenohumeral",
    "shoulders": "shoulder_glenohumeral",
    "shoulder_glenohumeral": "shoulder_glenohumeral",
    "rotator_cuff": "shoulder_glenohumeral",
    "rotator cuff": "shoulder_glenohumeral",
    "glenohumeral": "shoulder_glenohumeral",
    "subacromial": "shoulder_glenohumeral",
    "impingement": "shoulder_glenohumeral",
    # Knee
    "knee": "knee_patellofemoral",
    "knees": "knee_patellofemoral",
    "knee_patellofemoral": "knee_patellofemoral",
    "patellar": "knee_patellofemoral",
    "patella": "knee_patellofemoral",
    "patellar_tendon": "knee_patellofemoral",
    "patellofemoral": "knee_patellofemoral",
    "meniscus": "knee_patellofemoral",
    "runners_knee": "knee_patellofemoral",
    # Lumbar Spine / Lower Back
    "lumbar": "lumbar_spine",
    "lumbar_spine": "lumbar_spine",
    "lower_back": "lumbar_spine",
    "lower back": "lumbar_spine",
    "low_back": "lumbar_spine",
    "low back": "lumbar_spine",
    "l4_l5": "lumbar_spine",
    "si_joint": "lumbar_spine",
    "sacroiliac": "lumbar_spine",
    # Thoracic Spine / Upper Back
    "thoracic": "thoracic_spine",
    "thoracic_spine": "thoracic_spine",
    "upper_back": "thoracic_spine",
    "upper back": "thoracic_spine",
    "mid_back": "thoracic_spine",
    "mid back": "thoracic_spine",
    # Cervical Spine / Neck
    "cervical": "cervical_spine",
    "cervical_spine": "cervical_spine",
    "neck": "cervical_spine",
    # Hip
    "hip": "hip_femoroacetabular",
    "hips": "hip_femoroacetabular",
    "hip_femoroacetabular": "hip_femoroacetabular",
    "femoroacetabular": "hip_femoroacetabular",
    "hip_flexor": "hip_femoroacetabular",
    "hip flexor": "hip_femoroacetabular",
    "groin": "hip_femoroacetabular",
    # Elbow
    "elbow": "elbow_joint",
    "elbows": "elbow_joint",
    "elbow_joint": "elbow_joint",
    "tennis_elbow": "elbow_joint",
    "golfers_elbow": "elbow_joint",
    # Wrist
    "wrist": "wrist_joint",
    "wrists": "wrist_joint",
    "wrist_joint": "wrist_joint",
    "carpal_tunnel": "wrist_joint",
    # Ankle
    "ankle": "ankle_joint",
    "ankles": "ankle_joint",
    "ankle_joint": "ankle_joint",
    # Hamstrings
    "hamstring": "hamstrings",
    "hamstrings": "hamstrings",
    "biceps_femoris": "hamstrings",
    # Quadriceps
    "quad": "quadriceps",
    "quads": "quadriceps",
    "quadriceps": "quadriceps",
    "rectus_femoris": "quadriceps",
    # Pectorals
    "pec": "pectorals",
    "pecs": "pectorals",
    "pectoral": "pectorals",
    "pectorals": "pectorals",
    "chest": "pectorals",
    # Calves / Achilles
    "calf": "calves_achilles",
    "calves": "calves_achilles",
    "achilles": "calves_achilles",
    "achilles_tendon": "calves_achilles",
    "calves_achilles": "calves_achilles",
    "soleus": "calves_achilles",
    "gastrocnemius": "calves_achilles",
    # Traps / Rhomboids
    "trap": "trapezius_rhomboids",
    "traps": "trapezius_rhomboids",
    "trapezius": "trapezius_rhomboids",
    "rhomboid": "trapezius_rhomboids",
    "rhomboids": "trapezius_rhomboids",
    "trapezius_rhomboids": "trapezius_rhomboids",
    "scapular": "trapezius_rhomboids",
}


def resolve_canonical_region(raw_region_str: str) -> Optional[str]:
    """
    Resolves an arbitrary region string into an exact canonical region key.
    Handles legacy compound keys like 'right_shoulder' -> 'shoulder_glenohumeral'.
    """
    if not raw_region_str:
        return None

    cleaned = raw_region_str.lower().strip()
    # Direct match in canonical dictionary
    if cleaned in CANONICAL_REGIONS:
        return cleaned

    # Strip laterality prefixes if present
    for prefix in ("left_", "right_", "bilateral_", "l_", "r_"):
        if cleaned.startswith(prefix):
            cleaned = cleaned[len(prefix) :]
            break

    # Alias table lookup
    if cleaned in REGION_ALIASES:
        return REGION_ALIASES[cleaned]

    # Substring search through known aliases
    for alias, canonical in REGION_ALIASES.items():
        if alias in cleaned:
            return canonical

    return None
