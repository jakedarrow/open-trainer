from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import unittest

from trainer.recovery import BASELINE_DAYS, MIN_BASELINE_DAYS, recovery_days
from tests.test_trainer_queries import FakeDB
from trainer.trainer_metrics import digest
from trainer.trainer_queries import TrainerQueries

ZONE = "America/Los_Angeles"
NOW = datetime(2026, 12, 9, 20, tzinfo=timezone.utc)  # Dec 9, 12:00 Pacific
TODAY = date(2026, 12, 9)


def row(day, **over):
    """A full stored night: asleep 23:30 the evening before, awake 07:00 (Pacific)."""
    base = {
        "date": day,
        "resting_hr_bpm": Decimal("56.0"),
        "hrv_sdnn_ms": Decimal("60.00"),
        "sleep_hours": Decimal("7.50"),
        "sleep_deep_hours": Decimal("0.90"),
        "sleep_rem_hours": Decimal("1.60"),
        "wrist_temp_f": Decimal("97.30"),
        "sleeping_resp_rate_bpm": Decimal("14.50"),
        "oxygen_saturation_pct": Decimal("96.50"),
        # 07:30 UTC is 23:30 PST the evening before; 15:00 UTC is 07:00 PST.
        "sleep_start_time": datetime(*day.timetuple()[:3], 7, 30, tzinfo=timezone.utc),
        "sleep_end_time": datetime(*day.timetuple()[:3], 15, tzinfo=timezone.utc),
    }
    base.update(over)
    return base


def history(first, last, **over):
    return [
        row(first + timedelta(days=i), **over) for i in range((last - first).days + 1)
    ]


class RecoveryDaysTests(unittest.TestCase):
    def test_value_baseline_and_difference(self):
        rows = history(TODAY - timedelta(days=30), TODAY - timedelta(days=1))
        rows.append(
            row(
                TODAY,
                resting_hr_bpm=Decimal("65.0"),
                hrv_sdnn_ms=Decimal("50.25"),
                sleep_start_time=datetime(2026, 12, 9, 6, 45, tzinfo=timezone.utc),
            )
        )
        days, _ = recovery_days(rows, TODAY, 1, ZONE)
        metrics = days[0]["metrics"]
        self.assertEqual(
            metrics["resting_hr_bpm"],
            {
                "value": 65.0,
                "baseline": {"median": 56.0, "recorded_days": 28, "status": "ok"},
                "difference": 9.0,
            },
        )
        self.assertEqual(metrics["hrv_sdnn_ms"]["difference"], -9.75)
        # 22:45 the evening before vs the usual 23:30: 45 minutes earlier.
        start = metrics["sleep_start"]
        self.assertEqual(start["value"]["minutes_from_midnight"], -75)
        self.assertEqual(start["value"]["local_time"], "2026-12-08T22:45:00-08:00")
        self.assertEqual(start["baseline"]["median"], -30)
        self.assertEqual(start["difference"], -45)
        self.assertEqual(metrics["sleep_end"]["value"]["minutes_from_midnight"], 420)
        self.assertEqual(
            days[0]["baseline_window"],
            {"start": "2026-11-11", "end_inclusive": "2026-12-08"},
        )

    def test_sleep_times_are_wall_clock_on_a_daylight_saving_day(self):
        # Clocks spring forward at 02:00 on 2027-03-14 in Los Angeles.
        dst_day = date(2027, 3, 14)
        rows = history(dst_day - timedelta(days=28), dst_day - timedelta(days=1))
        rows.append(
            row(
                dst_day,
                # 07:30 UTC is 23:30 PST the evening before; 14:00 UTC is 07:00 PDT.
                sleep_start_time=datetime(2027, 3, 14, 7, 30, tzinfo=timezone.utc),
                sleep_end_time=datetime(2027, 3, 14, 14, tzinfo=timezone.utc),
            )
        )
        days, _ = recovery_days(rows, dst_day, 1, ZONE)
        metrics = days[0]["metrics"]
        self.assertEqual(
            metrics["sleep_start"]["value"],
            {"local_time": "2027-03-13T23:30:00-08:00", "minutes_from_midnight": -30},
        )
        self.assertEqual(metrics["sleep_start"]["difference"], 0)
        self.assertEqual(
            metrics["sleep_end"]["value"],
            {"local_time": "2027-03-14T07:00:00-07:00", "minutes_from_midnight": 420},
        )
        self.assertEqual(metrics["sleep_end"]["baseline"]["median"], 420)
        self.assertEqual(metrics["sleep_end"]["difference"], 0)

    def test_missing_days_are_null_never_zero_and_skipped_in_baseline(self):
        # Every other day is missing, including the first day of the window.
        rows = [
            r
            for i, r in enumerate(
                history(TODAY - timedelta(days=BASELINE_DAYS + 3), TODAY)
            )
            if i % 2 == 0 and r["date"] != TODAY - timedelta(days=1)
        ]
        # A stored null and stored zeros are also unknown.
        rows.append(
            row(
                TODAY - timedelta(days=1),
                resting_hr_bpm=None,
                hrv_sdnn_ms=Decimal("0"),
                oxygen_saturation_pct=Decimal("0.00"),
            )
        )
        days, _ = recovery_days(rows, TODAY, 3, ZONE)
        missing, zeros, _ = days
        self.assertFalse(missing["recorded"])
        self.assertIsNone(missing["evidence_ref"])
        for name, metric in missing["metrics"].items():
            self.assertIsNone(metric["value"], name)
            self.assertIsNone(metric["difference"], name)
        self.assertTrue(zeros["recorded"])
        for name in ("resting_hr_bpm", "hrv_sdnn_ms", "oxygen_saturation_pct"):
            self.assertIsNone(zeros["metrics"][name]["value"], name)
            self.assertIsNone(zeros["metrics"][name]["difference"], name)
        # The baseline counts only recorded days (half of 28), not zeros for gaps.
        self.assertEqual(
            zeros["metrics"]["sleep_hours"]["baseline"],
            {"median": 7.5, "recorded_days": 14, "status": "ok"},
        )

    def test_partial_today_is_marked_and_only_today(self):
        rows = history(TODAY - timedelta(days=40), TODAY)
        days, _ = recovery_days(rows, TODAY, 3, ZONE)
        self.assertEqual([d["partial"] for d in days], [False, False, True])
        self.assertEqual(days[-1]["date"], "2026-12-09")

    def test_baseline_with_too_few_days_is_unknown(self):
        first = TODAY - timedelta(days=MIN_BASELINE_DAYS - 1)
        rows = history(first, TODAY)  # 13 earlier days, one short of the minimum
        days, _ = recovery_days(rows, TODAY, 1, ZONE)
        for name, metric in days[0]["metrics"].items():
            self.assertIsNotNone(metric["value"], name)
            self.assertEqual(
                metric["baseline"],
                {
                    "median": None,
                    "recorded_days": MIN_BASELINE_DAYS - 1,
                    "status": "insufficient_data",
                },
                name,
            )
            self.assertIsNone(metric["difference"], name)
        # One more recorded day is enough.
        rows = history(first - timedelta(days=1), TODAY)
        days, _ = recovery_days(rows, TODAY, 1, ZONE)
        self.assertEqual(days[0]["metrics"]["hrv_sdnn_ms"]["baseline"]["status"], "ok")

    def test_unstaged_and_empty_sleep_is_unknown_but_a_staged_zero_stays(self):
        rows = [
            row(TODAY - timedelta(days=2), sleep_hours=Decimal("0.00")),
            row(
                TODAY - timedelta(days=1),
                sleep_deep_hours=Decimal("0.00"),
                sleep_rem_hours=Decimal("0.00"),
            ),
            row(TODAY, sleep_deep_hours=Decimal("0.00")),
        ]
        days, _ = recovery_days(rows, TODAY, 3, ZONE)
        empty, unstaged, staged = (d["metrics"] for d in days)
        for name in ("sleep_hours", "sleep_deep_hours", "sleep_rem_hours"):
            self.assertIsNone(empty[name]["value"], name)
        self.assertEqual(unstaged["sleep_hours"]["value"], 7.5)
        self.assertIsNone(unstaged["sleep_deep_hours"]["value"])
        self.assertIsNone(unstaged["sleep_rem_hours"]["value"])
        self.assertEqual(staged["sleep_deep_hours"]["value"], 0.0)
        self.assertEqual(staged["sleep_rem_hours"]["value"], 1.6)


class RecoveryQueryTests(unittest.TestCase):
    def test_query_is_read_only_scoped_and_carries_receipt(self):
        rows = history(TODAY - timedelta(days=35), TODAY - timedelta(days=1))
        db = FakeDB([None, {"home_tz": ZONE}, rows, []])
        result = TrainerQueries(db, "alex").query("recovery", now=NOW, days=7)
        self.assertIn("REPEATABLE READ READ ONLY", db.c.calls[0][0])
        self.assertTrue(
            all(
                sql.lstrip().startswith(("SELECT", "SET TRANSACTION"))
                for sql, _ in db.c.calls
            )
        )
        sql, params = db.c.calls[2]
        self.assertIn("FROM daily_metrics", sql)
        self.assertEqual(
            params, ("alex", date(2026, 11, 5), TODAY)
        )  # window plus the 28-day look-back
        self.assertEqual(
            result["window"],
            {
                "start": "2026-12-03",
                "end_inclusive": "2026-12-09",
                "includes_partial_today": True,
                "baseline_lookback_start": "2026-11-05",
            },
        )
        data = result["data"]
        self.assertEqual(len(data["days"]), 7)
        self.assertEqual(data["coverage"]["missing_dates"], ["2026-12-09"])
        self.assertEqual(data["coverage"]["days_with_any_record"], 6)
        # Values, baselines and differences only: no score or verdict per day.
        self.assertEqual(
            set(data["days"][0]),
            {
                "date",
                "partial",
                "recorded",
                "evidence_ref",
                "baseline_window",
                "metrics",
            },
        )
        self.assertEqual(
            set(data["days"][0]["metrics"]["wrist_temp_f"]),
            {"value", "baseline", "difference"},
        )
        refs = result["receipt"]["record_refs"]
        self.assertIn("metric:recovery:2026-11-05", refs)  # look-back day
        self.assertIn("metric:recovery:2026-12-08", refs)
        self.assertNotIn("metric:recovery:2026-12-09", refs)
        self.assertEqual(result["provenance"]["tables"], ["daily_metrics"])
        content = {k: v for k, v in result.items() if k not in ("query_id", "receipt")}
        self.assertEqual(result["receipt"]["result_hash"], digest(content))

    def test_days_are_bounded(self):
        with self.assertRaises(ValueError):
            TrainerQueries(FakeDB([]), "alex").query("recovery", now=NOW, days=0)


if __name__ == "__main__":
    unittest.main()
