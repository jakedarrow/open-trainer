"""The food report: one finished day of eating, judged and laid out from the log.

Every surface that shows a report uses `build`, so the verdict, the numbers and
the suggestion are the same everywhere. Nothing here is written by a model.

A day is on target only when its low protein estimate clears the target (see
docs/NUTRITION.md). Calories have no target, so they are shown and never judged.
"""

from collections import Counter
from datetime import date, timedelta
import json
import re

from trainer import bodyweight, nutrition

LOOKBACK_DAYS = 28
MAX_REPORTS = 14
AVERAGE_LOGGED_DAYS = 3
TOP_UP_MIN_PROTEIN_G = 10  # a serving worth suggesting
TOP_UP_MAX_SERVINGS = 3

_UNIT = r"(?:fl oz|oz|lb|g|cups?|gallons?|in)\b"


def whole(value):
    """Round half up, so 106.5 g reads as 107 g."""
    return int(float(value) + 0.5)


def tens(value):
    return whole(float(value) / 10) * 10


def item_label(text):
    """A logged item without its long notes, keeping an assumed size if it has none."""
    label = re.sub(r"\s*\([^()]*\)", "", text).strip()
    size = re.search(rf"\((~?[\d.\-]+ {_UNIT})(?! protein)", text)
    if size and not re.search(rf"\d[ -]?{_UNIT}", label):
        label += f", {size.group(1).replace('~', 'about ')}"
    label = re.sub(r"^(\d+) (\d+)[ -]?oz\b", "\\1 \u00d7 \\2 oz", label)
    label = label.replace("~", "")
    return label[:1].upper() + label[1:]


def verdict(protein, target):
    """(status, headline) for one day."""
    if target is None:
        return "no_target", "No protein target set yet"
    if protein["low"] >= target:
        return "on_target", "On target for protein"
    gap = target - protein["best"]
    if gap <= 0:
        return "close", "Close on protein, may be just under"
    if gap < 10:
        return "slightly_short", "Slightly short on protein"
    return "short", f"About {tens(gap)} g short on protein"


def usual_food(rows):
    """The high-protein portion the athlete logs most often, or None."""
    foods = {}
    used = Counter()
    for r in rows:
        nutrients = r.get("portion_nutrients") or {}
        grams = float(nutrients.get("protein_g") or 0)
        if r.get("portion_id") is None or grams < TOP_UP_MIN_PROTEIN_G:
            continue
        used[r["portion_id"]] += 1
        foods[r["portion_id"]] = {
            "name": r["portion_name"],
            "portion": r["portion_text"],
            "protein_g": grams,
        }
    if not used:
        return None
    best = min(used, key=lambda k: (-used[k], -foods[k]["protein_g"], k))
    return foods[best]


def top_up(gap, food):
    """How much protein to add today, and what that is in a food they already eat."""
    out = {"protein_g": max(tens(gap), 5), "food": None}
    if food:
        servings = min(
            max(1, whole(gap / food["protein_g"])),
            TOP_UP_MAX_SERVINGS,
        )
        out["food"] = {
            "name": food["name"][:1].upper() + food["name"][1:],
            "portion": food["portion"],
            "servings": servings,
            "protein_g": whole(servings * food["protein_g"]),
        }
    return out


def build(days, rows, limit):
    """Reports for finished, logged days, newest first.

    `days` are `nutrition.summarize` day summaries, oldest first; `rows` are the
    food_log rows behind them. Today is left out, since it isn't over.
    """
    logged = [d for d in days if d["logged"] and d["protein_g"] and not d["partial"]]
    today = date.fromisoformat(days[-1]["date"])
    food = usual_food(rows)
    # A total that leaves out an item's calories would read as a low day.
    uncounted = {str(r["local_date"]) for r in rows if "kcal" not in r["nutrients"]}
    calories = {
        d["date"]: d["kcal"]["best"]
        for d in logged
        if d["kcal"] and d["date"] not in uncounted
    }
    reports = []
    for index, day in enumerate(logged):
        protein, target = day["protein_g"], day["target_g"]
        status, headline = verdict(protein, target)
        recent = logged[max(0, index - AVERAGE_LOGGED_DAYS + 1) : index + 1]
        average = None
        if len(recent) == AVERAGE_LOGGED_DAYS:
            with_kcal = [calories[d["date"]] for d in recent if d["date"] in calories]
            average = {
                "days": len(recent),
                "protein_g": whole(
                    sum(d["protein_g"]["best"] for d in recent) / len(recent)
                ),
                "kcal": tens(sum(with_kcal) / len(with_kcal))
                if len(with_kcal) == len(recent)
                else None,
            }
        # The suggestion is for today, so only yesterday's report carries one.
        when = date.fromisoformat(day["date"])
        is_short = status in ("short", "slightly_short")
        suggestion = None
        if is_short and today - when == timedelta(days=1):
            suggestion = top_up(target - protein["best"], food)
        items = sorted(
            (
                {
                    "id": int(r["id"]),
                    "label": item_label(r["item"]),
                    "protein_g": whole(r["nutrients"].get("protein_g") or 0),
                }
                for r in rows
                if str(r["local_date"]) == day["date"]
            ),
            key=lambda i: (-i["protein_g"], i["id"]),
        )
        reports.append(
            {
                "date": day["date"],
                "status": status,
                "headline": headline,
                "target_g": target,
                "protein_g": {k: whole(protein[k]) for k in ("best", "low", "high")},
                "kcal": tens(calories[day["date"]])
                if day["date"] in calories
                else None,
                "average": average,
                "top_up": suggestion,
                "items": items,
            }
        )
    return reports[::-1][:limit]


def _document(value):
    return json.loads(value) if isinstance(value, str) else value


def read_reports(c, athlete, today, limit, bodyweight_state, goals):
    """Reports from PostgreSQL. Read-only."""
    start = today - timedelta(days=LOOKBACK_DAYS - 1)
    c.execute(
        """SELECT l.id, l.local_date, l.item, l.portion_id, l.amount, l.nutrients,
                  l.tolerance, l.status, p.name AS portion_name,
                  p.portion AS portion_text, p.nutrients AS portion_nutrients
           FROM food_log l
           LEFT JOIN food_portion p ON p.id = l.portion_id
           WHERE l.athlete_id=%s AND l.local_date>=%s AND l.local_date<=%s
           ORDER BY l.local_date, l.id""",
        (athlete, start, today),
    )
    rows = []
    for r in c.fetchall():
        r = dict(r)
        if not isinstance(r["local_date"], date):
            r["local_date"] = date.fromisoformat(str(r["local_date"]))
        r["nutrients"] = _document(r["nutrients"]) or {}
        r["portion_nutrients"] = _document(r.get("portion_nutrients"))
        rows.append(r)
    first = nutrition.week_start(start) - timedelta(
        days=7 * nutrition.TARGET_LOOKBACK_WEEKS + 7
    )
    records = bodyweight.weight_records(c, athlete, today, first, bodyweight_state)
    weights_lb = {
        d: round(r["weight_kg"] * bodyweight.LB_PER_KG, 1) for d, r in records.items()
    }
    rule = nutrition.protein_target_rule(goals)
    data = nutrition.summarize(rows, weights_lb, today, LOOKBACK_DAYS, rule)
    return build(data["days"], rows, limit)
