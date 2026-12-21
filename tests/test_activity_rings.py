import unittest
from datetime import datetime, timezone
from trainer.activity_rings import activity_ring_rows, RING_COLUMNS

NOW = datetime(2026, 10, 28, 18, tzinfo=timezone.utc)


def export(*rows):
    return "date," + ",".join(RING_COLUMNS) + "\n" + "\n".join(rows) + "\n"


class ActivityRingTests(unittest.TestCase):
    def test_older_export_and_missing_summary_are_unknown(self):
        self.assertEqual(
            activity_ring_rows("date,step_count\n2026-10-28,20\n", NOW, "UTC", 2)[
                "status"
            ],
            "ring_columns_not_exported",
        )
        result = activity_ring_rows(export("2026-10-28,,,,,,,"), NOW, "UTC", 1)
        self.assertEqual(result["status"], "summaries_unavailable")
        self.assertEqual(
            result["daily_records"][0]["closed"],
            dict(move=None, exercise=None, stand=None),
        )

    def test_per_day_goals_paused_zero_and_partial_today(self):
        result = activity_ring_rows(
            export(
                "2026-10-26,420,400,25,20,7,6,0",
                "2026-10-27,420,400,25,20,7,6,1",
                "2026-10-28,0,0,0,0,0,0,0",
            ),
            NOW,
            "UTC",
            3,
        )
        a, b, today = result["daily_records"]
        self.assertEqual(a["closed"], dict(move=True, exercise=True, stand=True))
        self.assertEqual(b["closed"], dict(move=None, exercise=None, stand=None))
        self.assertTrue(today["is_partial_today"])
        self.assertEqual(today["ring_move_kcal"], 0)
        self.assertIsNone(today["closed"]["move"])
        self.assertEqual(result["latest_observed_goals"]["date"], "2026-10-28")

    def test_timezone_window_and_no_goals_inferred_from_totals(self):
        now = datetime(2026, 10, 28, 2, tzinfo=timezone.utc)
        r = activity_ring_rows(
            export("2026-10-27,100,,10,,2,,0", "2026-10-28,900,400,60,20,9,6,0"),
            now,
            "America/Los_Angeles",
            1,
        )
        self.assertEqual(len(r["daily_records"]), 1)
        self.assertIsNone(r["latest_observed_goals"])
        self.assertIsNone(r["daily_records"][0]["closed"]["exercise"])

    def test_export_zone_controls_partial_today_during_travel(self):
        data = (
            "date,"
            + ",".join(RING_COLUMNS)
            + ",time_zone\n2026-10-29,100,400,10,20,2,6,0,Pacific/Auckland\n"
        )
        r = activity_ring_rows(data, NOW, "America/Los_Angeles", 1)
        self.assertEqual(r["timezone"], "Pacific/Auckland")
        self.assertEqual(r["daily_records"][0]["date"], "2026-10-29")
        self.assertTrue(r["daily_records"][0]["is_partial_today"])

    def test_invalid_summaries_fail_instead_of_becoming_completed(self):
        for row in (
            "2026-10-28,nan,400,20,20,6,6,0",
            "2026-10-28,-1,400,20,20,6,6,0",
            "2026-10-28,100,400,20,20,6,6,2",
        ):
            with self.subTest(row=row), self.assertRaises(ValueError):
                activity_ring_rows(export(row), NOW, "UTC", 1)
