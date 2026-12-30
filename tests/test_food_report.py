"""The food report shared by the app and the Discord summary (invented numbers)."""

from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
import json
import unittest
from unittest.mock import patch

from tests.test_health_upload import TOKEN_HASH, request
from trainer import food_report, mobile_api, nutrition
from trainer.server import create_app

TODAY = date(2030, 1, 16)
MILK = {
    "portion_id": 7,
    "portion_name": "oat shake",
    "portion_text": "8 fl oz (1 cup)",
    "portion_nutrients": {"protein_g": 14.0, "kcal": 130},
}


def row(row_id, days_ago, item, grams, kcal=300, tolerance=0.1, **extra):
    return {
        "id": row_id,
        "local_date": TODAY - timedelta(days=days_ago),
        "item": item,
        "portion_id": None,
        "amount": 1,
        "nutrients": {"protein_g": grams, "kcal": kcal},
        "tolerance": tolerance,
        "status": "estimated",
        **extra,
    }


def summaries(rows, target=150):
    with patch(
        "trainer.nutrition.weekly_target",
        return_value={"week_start": "2030-01-14", "target_g": target},
    ):
        return nutrition.summarize(rows, {}, TODAY, 28, {"g_per_lb": 0.8})["days"]


def reports(rows, target=150, limit=7):
    return food_report.build(summaries(rows, target), rows, limit)


class VerdictTests(unittest.TestCase):
    def test_every_verdict(self):
        cases = [
            ((160, 150, 170), 150, "on_target", "On target for protein"),
            ((160, 149, 170), 150, "close", "Close on protein, may be just under"),
            ((150, 140, 160), 150, "close", "Close on protein, may be just under"),
            ((149, 140, 160), 150, "slightly_short", "Slightly short on protein"),
            ((140.1, 130, 150), 150, "slightly_short", "Slightly short on protein"),
            ((140, 130, 150), 150, "short", "About 10 g short on protein"),
            ((101.5, 90, 110), 150, "short", "About 50 g short on protein"),
            ((101.5, 90, 110), None, "no_target", "No protein target set yet"),
        ]
        for (best, low, high), target, status, headline in cases:
            with self.subTest(best=best, target=target):
                protein = {"best": best, "low": low, "high": high}
                self.assertEqual(
                    food_report.verdict(protein, target), (status, headline)
                )

    def test_rounds_half_up(self):
        self.assertEqual(
            [food_report.whole(v) for v in (12.5, 106.5, 0.4)], [13, 107, 0]
        )


class ItemLabelTests(unittest.TestCase):
    def test_labels(self):
        cases = {
            "1 microwave curry (~10 oz meal with rice)": "1 microwave curry, about 10 oz",
            "3/8 gallon regular milk (48 fl oz / 6 cups)": "3/8 gallon regular milk",
            "2 7oz glasses of oat shake (14 fl oz)": "2 \u00d7 7 oz glasses of oat shake",
            "2 7-oz glasses of oat shake": "2 \u00d7 7 oz glasses of oat shake",
            "1.5 scoops powder (~24 g protein/scoop)": "1.5 scoops powder",
            "breakfast plate (3 eggs, toast)": "Breakfast plate",
            "7 ~3x5 in slices of pizza": "7 3x5 in slices of pizza",
        }
        for text, label in cases.items():
            with self.subTest(text=text):
                self.assertEqual(food_report.item_label(text), label)


class BuildTests(unittest.TestCase):
    def test_newest_first_without_today_or_empty_days(self):
        rows = [row(1, 4, "soup", 100), row(2, 1, "stew", 160), row(3, 0, "egg", 6)]
        self.assertEqual(
            [r["date"] for r in reports(rows)], ["2030-01-15", "2030-01-12"]
        )
        self.assertEqual(len(reports(rows, limit=1)), 1)
        self.assertEqual(reports([]), [])

    def test_items_are_sorted_and_belong_to_the_day(self):
        rows = [row(1, 1, "rice", 5), row(2, 1, "beans", 20), row(3, 2, "fish", 40)]
        self.assertEqual(
            [i["label"] for i in reports(rows)[0]["items"]], ["Beans", "Rice"]
        )

    def test_average_needs_three_logged_days(self):
        rows = [row(1, 5, "a", 90, 2000), row(2, 3, "b", 120, 2300)]
        self.assertIsNone(reports(rows)[0]["average"])
        rows.append(row(3, 1, "c", 150, 2600))
        newest, middle, _ = reports(rows)
        self.assertEqual(newest["average"], {"days": 3, "protein_g": 120, "kcal": 2300})
        self.assertIsNone(middle["average"])

    def test_missing_calories_are_unknown_not_zero(self):
        rows = [row(i, i, "a", 100) for i in (1, 2, 3)]
        del rows[0]["nutrients"]["kcal"]
        newest = reports(rows)[0]
        self.assertIsNone(newest["kcal"])
        self.assertIsNone(newest["average"]["kcal"])

    def test_top_up_uses_the_usual_food_and_only_for_yesterday(self):
        rows = [
            row(1, 3, "steak", 60),
            row(2, 2, "oat shake", 14, **MILK),
            row(3, 1, "oat shake", 122, **MILK),
        ]
        newest, older, _ = reports(rows)
        self.assertEqual(
            newest["top_up"],
            {
                "protein_g": 30,
                "food": {
                    "name": "Oat shake",
                    "portion": "8 fl oz (1 cup)",
                    "servings": 2,
                    "protein_g": 28,
                },
            },
        )
        self.assertEqual(older["status"], "short")
        self.assertIsNone(older["top_up"])

    def test_top_up_is_capped_and_works_without_a_usual_food(self):
        big = food_report.top_up(120, {"name": "x", "portion": "y", "protein_g": 14})
        self.assertEqual(big["protein_g"], 120)
        self.assertEqual((big["food"]["servings"], big["food"]["protein_g"]), (3, 42))
        self.assertEqual(food_report.top_up(3, None), {"protein_g": 5, "food": None})

    def test_no_top_up_when_target_is_met_or_unknown(self):
        rows = [row(1, 1, "stew", 151)]
        self.assertEqual(reports(rows)[0]["status"], "close")
        self.assertIsNone(reports(rows)[0]["top_up"])
        self.assertIsNone(reports(rows, target=None)[0]["top_up"])


class Cursor:
    def __init__(self, rows):
        self.rows, self.result = rows, []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def execute(self, sql, params=()):
        self.result = self.rows if "from food_log" in sql.lower() else []

    def fetchone(self):
        return None

    def fetchall(self):
        return self.result


class DB:
    def __init__(self, rows):
        self.rows = rows

    @contextmanager
    def get_cursor(self):
        yield Cursor(self.rows)


class EndpointTests(unittest.TestCase):
    def setUp(self):
        stored = dict(row(1, 1, "stew", 100), portion_nutrients=None)
        stored["nutrients"] = json.dumps(stored["nutrients"])
        stored["local_date"] = str(stored["local_date"])
        self.db = DB([stored])
        for p in (
            patch("trainer.migrate.check"),
            patch("trainer.mobile_api._fetch_athlete", return_value={}),
            patch("trainer.mobile_api._athlete_zone", return_value="UTC"),
            patch("trainer.mobile_api.state_store.read_key", return_value=None),
            patch("trainer.food_report.bodyweight.weight_records", return_value={}),
        ):
            p.start()
            self.addCleanup(p.stop)

    def test_reads_stored_rows(self):
        now = datetime(2030, 1, 16, 18, tzinfo=timezone.utc)
        payload = mobile_api.read_nutrition_reports(self.db, "alex", now=now)
        self.assertEqual((payload["version"], payload["today"]), (1, "2030-01-16"))
        self.assertEqual(
            [(r["date"], r["status"]) for r in payload["reports"]],
            [("2030-01-15", "no_target")],
        )

    def test_route_needs_a_token_and_a_valid_limit(self):
        app = create_app(db=self.db, token_hash=TOKEN_HASH, athlete="alex")
        get = {"PATH_INFO": "/v1/nutrition/reports", "REQUEST_METHOD": "GET"}
        self.assertEqual(request(app, b"", **get)[0], 200)
        self.assertEqual(request(app, b"", **get, QUERY_STRING="limit=x")[0], 422)
        self.assertEqual(
            request(app, b"", **get, HTTP_AUTHORIZATION="Bearer nope")[0], 401
        )


if __name__ == "__main__":
    unittest.main()
