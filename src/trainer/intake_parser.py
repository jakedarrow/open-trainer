"""Load the exercise taxonomy (exercise_taxonomy.json)."""

import json
from pathlib import Path
from typing import Optional


def load_taxonomy(taxonomy_path: Optional[str] = None) -> dict:
    """Return the taxonomy at taxonomy_path (default: the package's), or {} if missing."""
    default_path = Path(__file__).parent / "data" / "exercise_taxonomy.json"
    target = Path(taxonomy_path) if taxonomy_path else default_path
    if target.is_file():
        with open(target, "r", encoding="utf-8") as f:
            return json.load(f)
    return {}
