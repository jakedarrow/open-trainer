"""Source-faithful Hevy workout normalization and paging.

Exercise names are matched exactly (ignoring punctuation and word order).
A machine press must never silently become a barbell press.
"""

from collections import defaultdict
from datetime import datetime

from trainer.exercise_library import exercise_name, titles


def timestamp(value):
    dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if dt.tzinfo is None:
        raise ValueError("Workout timestamps must include a timezone")
    return dt


def canonical_hevy_workout(raw, taxonomy):
    """Preserve every exercise occurrence and set independently of taxonomy guesses."""
    workout_id = str(raw["id"])
    start, end = timestamp(raw["start_time"]), timestamp(raw["end_time"])
    if end < start:
        raise ValueError("Workout ends before it starts")
    workout = {
        "external_id": workout_id,
        "workout_type": "strength",
        "start_time": raw["start_time"],
        "end_time": raw["end_time"],
        "duration_min": (end - start).total_seconds() / 60,
        "notes": raw.get("title"),
    }
    aliases = defaultdict(set)
    for key, item in taxonomy.items():
        for name in titles(item):
            aliases[exercise_name(name)].add(key)
    sets = []
    for exercise_index, exercise in enumerate(raw.get("exercises", [])):
        title = exercise["title"]
        template = str(exercise.get("exercise_template_id") or "unknown")
        exact = aliases[exercise_name(title)]
        exercise_id = next(iter(exact)) if len(exact) == 1 else f"hevy_{template}"
        for index, item in enumerate(exercise.get("sets", [])):
            sets.append(
                {
                    "external_id": f"hevy_{workout_id}_{exercise_index}_{index}",
                    "workout_external_id": workout_id,
                    "exercise_id": exercise_id,
                    "exercise_title": title,
                    "weight_kg": item.get("weight_kg"),
                    "reps": item.get("reps"),
                    "rpe": item.get("rpe"),
                    "set_type": item.get("type") or "normal",
                    "set_order": index + 1,
                    "performed_at": raw["start_time"],
                }
            )
    return workout, sets


def fetch_hevy_window(bridge, start, max_pages=100):
    """Fetch every page needed for a time window, including edits to recent workouts."""
    workouts, seen = [], set()
    for page in range(1, max_pages + 1):
        batch = bridge.get_workouts(page=page, page_size=5)
        if not batch:
            return workouts
        ids = [str(w["id"]) for w in batch]
        if len(set(ids)) != len(ids) or seen.intersection(ids):
            raise ValueError("Hevy repeated workout IDs while paginating")
        seen.update(ids)
        workouts.extend(w for w in batch if timestamp(w["start_time"]) >= start)
        if any(timestamp(w["start_time"]) < start for w in batch):
            return workouts
    raise ValueError("Hevy pagination limit reached; import is incomplete")
