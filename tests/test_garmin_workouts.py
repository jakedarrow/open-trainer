"""Garmin workout files and the watch's own read-only token."""

from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import struct
import unittest
from unittest.mock import MagicMock, patch

from tests.test_health_upload import TOKEN, TOKEN_HASH, request
from tests.test_running_workout_delivery import fixture
from trainer import garmin_workouts
from trainer.garmin_workouts import (
    fit_workout,
    read_garmin_workout_file,
    read_garmin_workouts,
    watch_token,
)
from trainer.running_workout_delivery import validate_document
from trainer.server import create_app

RUN_ID = "1b9d6bcd-bbfd-4b2d-9b5d-ab8dfbbd4bed"
WATCH_TOKEN = watch_token(hashlib.sha256(TOKEN.encode()).hexdigest())


def a_run(**changes):
    document, approval = fixture()
    document["workouts"][0].update({"id": RUN_ID, **changes})
    return validate_document(document, approval)["workouts"][0]


def decode(data):
    """Read back a FIT file: [(message number, {field number: value})]."""
    size, _, _, length, tag, header_crc = struct.unpack("<BBHI4sH", data[:14])
    assert (size, tag, length) == (14, b".FIT", len(data) - 16)
    assert header_crc == garmin_workouts._crc(data[:12])
    assert garmin_workouts._crc(data) == 0  # a CRC-16 over its own checksum is zero
    codes = {0x00: "B", 0x84: "H", 0x86: "I", 0x8C: "I"}
    messages, at, end = [], 14, len(data) - 2
    while at < end:
        assert data[at] == 0x40
        number, count = struct.unpack("<HB", data[at + 3 : at + 6])
        at += 6
        layout = [tuple(data[at + 3 * i : at + 3 * i + 3]) for i in range(count)]
        at += 3 * count + 1  # and the data record's header
        values = {}
        for field, length, base in layout:
            raw = data[at : at + length]
            values[field] = (
                raw.rstrip(b"\0").decode()
                if base == 0x07
                else struct.unpack("<" + codes[base], raw)[0]
            )
            at += length
        messages.append((number, values))
    return messages


def steps(run):
    return [values for number, values in decode(fit_workout(run)) if number == 27]


class FitFileTests(unittest.TestCase):
    def test_interval_run_becomes_warmup_repeats_and_cooldown(self):
        messages = decode(fit_workout(a_run()))
        self.assertEqual(messages[0][1][0], 5)  # a workout file
        workout = messages[1][1]
        self.assertEqual((workout[4], workout[11]), (1, 0))  # running, any
        self.assertEqual(workout[8], "Oct 31 Walk/jog")
        rows = [values for _, values in messages[2:]]
        self.assertEqual(workout[6], len(rows))
        self.assertEqual([r[254] for r in rows], [0, 1, 2, 3, 4])
        self.assertEqual(
            [(r.get(0), r[1], r[2], r.get(7)) for r in rows],
            [
                ("Warm up", 0, 300_000, 2),
                ("Run", 0, 90_000, 0),
                ("Recover", 0, 60_000, 1),
                (None, 6, 1, None),  # repeat from step 1
                ("Cool down", 0, 300_000, 3),
            ],
        )
        self.assertEqual(rows[3][4], 6)  # six times
        self.assertEqual({r[3] for r in rows}, {2})  # nothing invents a target

    def test_last_jog_runs_straight_into_the_cooldown(self):
        intervals = [
            {"work_seconds": 240, "recovery_seconds": 60, "repetitions": 4},
            {"work_seconds": 240, "recovery_seconds": 0, "repetitions": 1},
        ]
        names = [s.get(0) for s in steps(a_run(intervals=intervals))]
        self.assertEqual(names, ["Warm up", "Run", "Recover", None, "Run", "Cool down"])

    def target(self, **interval):
        base = {"work_seconds": 90, "recovery_seconds": 60, "repetitions": 6}
        step = steps(a_run(intervals=[{**base, **interval}]))[1]
        return step[3], step[4], step[5], step[6]

    def test_targets(self):
        pace = {"fastest_seconds_per_mile": 540, "slowest_seconds_per_mile": 600}
        speeds = (0, 0, 2682, 2980)  # mm/s: 10:00/mi up to 9:00/mi
        self.assertEqual(self.target(work_pace_limit=pace), speeds)
        self.assertEqual(self.target(work_alert={"type": "pace_range", **pace}), speeds)
        for alert, expected in (
            ({"type": "pace_threshold", "seconds_per_mile": 555}, (0, 0, 2823, 2980)),
            ({"type": "heart_rate_zone", "zone": 2}, (1, 2, 0, 0)),
            (
                {"type": "heart_rate_range", "min_bpm": 130, "max_bpm": 145},
                (1, 0, 230, 245),
            ),
            (
                {"type": "power_range", "min_watts": 200, "max_watts": 240},
                (4, 0, 1200, 1240),
            ),
            ({"type": "power_threshold", "watts": 200}, (4, 0, 1190, 1210)),
        ):
            with self.subTest(alert["type"]):
                self.assertEqual(self.target(work_alert=alert), expected)

    def test_cadence_is_named_instead_of_becoming_a_target(self):
        alert = {"type": "cadence_range", "min_spm": 170, "max_spm": 180}
        base = {"work_seconds": 90, "recovery_seconds": 60, "repetitions": 6}
        step = steps(a_run(intervals=[{**base, "work_alert": alert}]))[1]
        self.assertEqual((step[0], step[3]), ("Run 170-180spm", 2))

    def test_pacer_is_one_distance_step(self):
        run = a_run(
            pacer={"distance_meters": 5000, "target_seconds": 1500},
            warmup_seconds=0,
            cooldown_seconds=0,
            intervals=[],
        )
        (step,) = steps(run)
        self.assertEqual((step[1], step[2], step[3]), (1, 500_000, 0))
        self.assertLess(step[5], 5000 / 1500 * 1000)
        self.assertGreater(step[6], 5000 / 1500 * 1000)

    def test_indoor_and_long_names(self):
        messages = decode(fit_workout(a_run(location="indoor", title="é" * 200)))
        self.assertEqual(messages[1][1][11], 1)
        self.assertLessEqual(len(messages[1][1][8].encode()), 30)

    def test_same_run_gives_the_same_file(self):
        self.assertEqual(fit_workout(a_run()), fit_workout(a_run()))
        self.assertNotEqual(fit_workout(a_run()), fit_workout(a_run(title="Other")))


class ListTests(unittest.TestCase):
    def read(self, reader, *args, now):
        document, approval = fixture()
        document["workouts"][0]["id"] = RUN_ID.upper()
        document["workouts"].append(
            {
                **deepcopy(document["workouts"][0]),
                "id": "2" + RUN_ID[1:],
                "scheduled_at": "2026-10-28T10:00:00-05:00",
            }
        )
        plan = validate_document(document, approval)
        with patch.object(garmin_workouts, "read_running_workouts", return_value=plan):
            return reader(None, "a", *args, now=now)

    def test_lists_today_and_later_in_the_runs_own_time_zone(self):
        early = datetime(2026, 10, 27, 12, tzinfo=timezone.utc)
        rows = self.read(read_garmin_workouts, now=early)["workouts"]
        self.assertEqual([r["day"] for r in rows], ["Wed Oct 28", "Sat Oct 31"])
        self.assertEqual((rows[1]["date"], rows[1]["minutes"]), ("2026-10-31", 25))
        self.assertEqual(len(rows[1]["rev"]), 8)
        # Still Saturday evening in Chicago, though already Sunday in UTC.
        late = datetime(2026, 11, 1, 2, tzinfo=timezone.utc)
        rows = self.read(read_garmin_workouts, now=late)["workouts"]
        self.assertEqual([r["day"] for r in rows], ["Sat Oct 31"])
        after = datetime(2026, 11, 1, 12, tzinfo=timezone.utc)
        self.assertEqual(self.read(read_garmin_workouts, now=after)["workouts"], [])

    def test_file_lookup(self):
        now = datetime(2026, 10, 27, 12, tzinfo=timezone.utc)
        data = self.read(read_garmin_workout_file, RUN_ID, now=now)
        self.assertEqual(decode(data)[1][1][8], "Oct 31 Walk/jog")
        self.assertIsNone(self.read(read_garmin_workout_file, "nope", now=now))


class ServerTests(unittest.TestCase):
    def test_watch_token_matches_the_phone_app(self):
        # The Android app's tests check the same pair.
        phone = hashlib.sha256(b"watch-vector-token-0123456789abcdef").hexdigest()
        self.assertEqual(
            watch_token(phone),
            "bfc7751d51091b7081c09b80067094b761f21f165bd6f14d29f15f915ff3bc33",
        )

    def setUp(self):
        self.app = create_app(MagicMock(), TOKEN_HASH, "garmin-test")
        checked = patch("trainer.migrate.check")
        checked.start()
        self.addCleanup(checked.stop)

    def get(self, path, token=TOKEN, method="GET"):
        env = {
            "PATH_INFO": path,
            "REQUEST_METHOD": method,
            "HTTP_AUTHORIZATION": "Bearer " + token,
        }
        return request(self.app, b"", **env)

    def test_watch_token_reads_runs_and_nothing_else(self):
        plan = {"version": 1, "workouts": []}
        name = "trainer.garmin_workouts.read_garmin_workouts"
        with patch(name, return_value=plan):
            for token in (TOKEN, WATCH_TOKEN):
                status, payload, _ = self.get("/v1/garmin/workouts", token)
                self.assertEqual((status, payload), (200, plan))
            self.assertEqual(self.get("/v1/garmin/workouts", "wrong")[0], 401)
            self.assertEqual(self.get("/v1/garmin/workouts", TOKEN_HASH)[0], 401)
        for path in ("/v1/status", "/v1/training/week", "/v1/metrics/overview"):
            self.assertEqual(self.get(path, WATCH_TOKEN)[0], 401)
        for path in ("/v1/bodyweight", "/v1/health/batches"):
            self.assertEqual(self.get(path, WATCH_TOKEN, "POST")[0], 401)

    def test_file_route(self):
        name = "trainer.garmin_workouts.read_garmin_workout_file"
        path = f"/v1/garmin/workouts/{RUN_ID}.fit"
        response = []
        env = {
            "PATH_INFO": path,
            "REQUEST_METHOD": "GET",
            "HTTP_AUTHORIZATION": "Bearer " + WATCH_TOKEN,
        }
        with patch(name, return_value=b"FITDATA"):
            body = b"".join(self.app(env, lambda *args: response.append(args)))
        headers = dict(response[0][1])
        self.assertEqual((response[0][0], body), ("200 OK", b"FITDATA"))
        self.assertEqual(headers["Content-Type"], "application/fit")
        self.assertEqual(headers["Content-Length"], "7")
        with patch(name, return_value=None):
            self.assertEqual(self.get(path, WATCH_TOKEN)[0], 404)
        self.assertEqual(self.get("/v1/garmin/workouts/../status.fit")[0], 404)
        self.assertEqual(self.get(path, TOKEN, "POST")[0], 404)


if __name__ == "__main__":
    unittest.main()
