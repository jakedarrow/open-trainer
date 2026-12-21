from datetime import datetime, timezone
import unittest

from trainer.trainer_core import aware_instant, instant, overlaps

UTC = timezone.utc


class InstantTests(unittest.TestCase):
    def test_aware_strings_and_z_suffix_parse_the_same_way_under_both_policies(self):
        expected = datetime(2026, 11, 27, 15, 35, tzinfo=UTC)
        for text in ("2026-11-27T15:35:00Z", "2026-11-27T07:35:00-08:00"):
            for policy in ("accept", "reject"):
                self.assertEqual(instant(text, naive=policy), expected)
            self.assertEqual(aware_instant(text), expected)

    def test_naive_time_is_accepted_unchanged_by_default(self):
        parsed = instant("2026-11-27T07:35:00")
        self.assertEqual(parsed, datetime(2026, 11, 27, 7, 35))  # noqa: DTZ001 - naive on purpose: the test checks naive input
        self.assertIsNone(parsed.tzinfo)
        naive = datetime(2026, 11, 27, 7, 35)  # noqa: DTZ001 - naive on purpose: the test checks naive input
        self.assertIs(instant(naive), naive)
        self.assertIs(instant(naive, naive="accept"), naive)

    def test_naive_time_is_rejected_when_asked(self):
        for value in ("2026-11-27T07:35:00", datetime(2026, 11, 27, 7, 35)):  # noqa: DTZ001 - naive on purpose: the test checks naive input
            for parse in (lambda v: instant(v, naive="reject"), aware_instant):
                with self.assertRaisesRegex(ValueError, "aware_time_required"):
                    parse(value)

    def test_unknown_policy_is_an_error_not_a_silent_default(self):
        with self.assertRaises(ValueError):
            instant("2026-11-27T07:35:00Z", naive="coerce")

    def test_lenient_callers_still_handle_naive_workout_times(self):
        # overlaps() is a lenient caller: naive start/end pairs keep working.
        a = {"kind": "run", "start_time": "2026-11-27T07:00:00"}
        a["end_time"] = "2026-11-27T08:00:00"
        b = {"kind": "run", "start_time": "2026-11-27T07:10:00"}
        b["end_time"] = "2026-11-27T08:10:00"
        self.assertTrue(overlaps(a, b))


if __name__ == "__main__":
    unittest.main()
