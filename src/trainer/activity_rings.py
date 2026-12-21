"""Read Activity summaries from the existing receipt-backed HealthKit export.

No schema migration or second ingestion path: uploads already retain their CSVs.
Missing summaries and unavailable goals remain unknown, never zero/completed.
"""

import csv
from datetime import timedelta
import io
import math
from zoneinfo import ZoneInfo

RING_COLUMNS = (
    "ring_move_kcal",
    "ring_move_goal_kcal",
    "ring_exercise_minutes",
    "ring_exercise_goal_minutes",
    "ring_stand_hours",
    "ring_stand_goal_hours",
    "ring_paused",
)


def activity_ring_rows(csv_text, now, zone, days):
    today = now.astimezone(ZoneInfo(zone)).date()
    start = today - timedelta(days=days - 1)
    result = {
        "source": "healthkit_activity_summary",
        "daily_records": [],
        "latest_observed_goals": None,
        "missing_dates": [],
        "limitations": [
            "Today is partial; ring closure is not a training prescription.",
            "No summaries may mean missing permission or unavailable data.",
            "History is bounded by the latest rolling export and retained upload.",
        ],
    }
    if not csv_text:
        result["status"] = "upload_content_unavailable"
        return result
    reader = csv.DictReader(io.StringIO(csv_text))
    if not set(RING_COLUMNS) <= set(reader.fieldnames or []):
        result["status"] = "ring_columns_not_exported"
        return result
    rows = list(reader)
    export_zones = {row["time_zone"] for row in rows if row.get("time_zone")}
    if len(export_zones) > 1:
        raise ValueError("mixed_activity_summary_timezones")
    if export_zones:
        zone = export_zones.pop()
        today = now.astimezone(ZoneInfo(zone)).date()
        start = today - timedelta(days=days - 1)
    result["timezone"] = zone
    from datetime import date

    seen = set()
    for row in rows:
        day = date.fromisoformat(row["date"])
        if day in seen:
            raise ValueError("duplicate_activity_summary_date")
        seen.add(day)
        if not start <= day <= today:
            continue
        values = {}
        for key in RING_COLUMNS:
            raw = row.get(key)
            value = float(raw) if raw and raw.strip() else None
            if value is not None and (not math.isfinite(value) or value < 0):
                raise ValueError("invalid_activity_summary")
            values[key] = value
        if values["ring_paused"] not in (None, 0, 1):
            raise ValueError("invalid_activity_summary_pause")
        closed = {}
        for name, actual, goal in (
            ("move", RING_COLUMNS[0], RING_COLUMNS[1]),
            ("exercise", RING_COLUMNS[2], RING_COLUMNS[3]),
            ("stand", RING_COLUMNS[4], RING_COLUMNS[5]),
        ):
            closed[name] = (
                values[actual] >= values[goal]
                if values[actual] is not None
                and values[goal] is not None
                and values[goal] > 0
                and values["ring_paused"] == 0
                else None
            )
        result["daily_records"].append(
            {
                "date": str(day),
                **values,
                "is_partial_today": day == today,
                "closed": closed,
            }
        )
    result["daily_records"].sort(key=lambda row: row["date"])
    for row in reversed(result["daily_records"]):
        goals = {k: row[k] for k in RING_COLUMNS if "goal" in k}
        if any(v is not None for v in goals.values()):
            result["latest_observed_goals"] = {"date": row["date"], **goals}
            break
    available = {
        r["date"]
        for r in result["daily_records"]
        if any(r[k] is not None for k in RING_COLUMNS)
    }
    result["missing_dates"] = [
        str(start + timedelta(days=i))
        for i in range(days)
        if str(start + timedelta(days=i)) not in available
    ]
    result["status"] = "available" if available else "summaries_unavailable"
    return result
