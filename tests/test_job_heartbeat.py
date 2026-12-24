"""GitHub runs the trainer's jobs only when the Pi hasn't."""

import copy
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import unittest
from unittest.mock import patch
from uuid import uuid4

from trainer import job_heartbeat as hb

from trainer.commands import pi_recently_ran

ROOT = Path(__file__).resolve().parents[1]

UTC = timezone.utc
NOW = datetime(2026, 12, 9, 18, 0, tzinfo=UTC)  # 10:00 Pacific, outside quiet hours
NIGHT = datetime(2026, 12, 9, 7, 0, tzinfo=UTC)  # 23:00 Pacific


class Runner(unittest.TestCase):
    def test_runner_comes_from_the_environment_and_unknown_is_never_the_pi(self):
        for value, expected in (
            (None, "unknown"),
            ("", "unknown"),
            ("pi", "pi"),
            (" PI ", "pi"),
            ("github", "github"),
            ("github_manual", "github_manual"),
            ("raspberrypi", "unknown"),
        ):
            env = {} if value is None else {"TRAINER_RUNNER": value}
            with patch.dict(os.environ, env, clear=True):
                self.assertEqual(hb.runner(), expected, value)


class Windows(unittest.TestCase):
    def test_checkins_pi_recent_skips_and_stale_or_never_runs(self):
        self.assertTrue(hb.pi_recent(NOW - timedelta(minutes=14), NOW, "checkins"))
        self.assertTrue(hb.pi_recent(NOW - timedelta(minutes=45), NOW, "checkins"))
        self.assertFalse(hb.pi_recent(NOW - timedelta(minutes=46), NOW, "checkins"))
        self.assertFalse(hb.pi_recent(None, NOW, "checkins"))

    def test_ingestion_counts_the_latest_slot_whose_grace_has_passed(self):
        slot = datetime(2026, 12, 9, 13, 23, tzinfo=UTC)
        on_time = slot + timedelta(minutes=3)
        # GitHub hours late: the Pi's on-time run covers it.
        self.assertTrue(hb.pi_recent(on_time, slot + timedelta(hours=7), "ingestion"))
        # Pi missed this slot and its 2 h grace is over: run.
        previous = slot - timedelta(hours=12) + timedelta(minutes=3)
        self.assertFalse(hb.pi_recent(previous, slot + timedelta(hours=3), "ingestion"))
        # Within the grace the Pi isn't late yet; the previous slot is what counts.
        self.assertTrue(
            hb.pi_recent(previous, slot + timedelta(minutes=30), "ingestion")
        )
        # A run a few minutes early still counts for its slot.
        self.assertTrue(
            hb.pi_recent(
                slot - timedelta(minutes=5), slot + timedelta(hours=3), "ingestion"
            )
        )
        self.assertFalse(hb.pi_recent(None, NOW, "ingestion"))

    def test_last_due_slot_crosses_midnight(self):
        now = datetime(2026, 12, 9, 2, 0, tzinfo=UTC)  # 01:23 grace not over yet
        self.assertEqual(
            hb.last_due_slot(now), datetime(2026, 12, 8, 13, 23, tzinfo=UTC)
        )


class Cursor:
    def __init__(self, row=None, error=None):
        self.row, self.error, self.calls = row, error, []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params):
        self.calls.append(params)
        if self.error:
            raise self.error

    def fetchone(self):
        return self.row


class Conn:
    def __init__(self, cursor):
        self._cursor, self.closed = cursor, False

    def cursor(self):
        return self._cursor

    def close(self):
        self.closed = True


class SkipScript(unittest.TestCase):
    def decide(self, row=None, error=None, job="checkins", url="postgres://x"):
        conn = Conn(Cursor(row, error))
        with patch.dict(os.environ, {"TRAINER_ATHLETE_ID": "alex"}):
            result = pi_recently_ran.decide(job, lambda u: conn, url)
        if url and job in hb.JOBS:
            self.assertTrue(conn.closed)
        return result

    def test_pi_recent_skips(self):
        code, reason = self.decide((NOW - timedelta(minutes=10), NOW))
        self.assertEqual((code, reason), (pi_recently_ran.SKIP, "pi_recent"))

    def test_pi_stale_runs(self):
        code, _ = self.decide((NOW - timedelta(hours=2), NOW))
        self.assertEqual(code, pi_recently_ran.RUN)

    def test_never_ran_on_the_pi_runs(self):
        code, _ = self.decide((None, NOW))
        self.assertEqual(code, pi_recently_ran.RUN)

    def test_database_check_failure_runs(self):
        for error in (RuntimeError("no table"), TimeoutError()):
            code, reason = self.decide(error=error)
            self.assertEqual(code, pi_recently_ran.RUN)
            self.assertTrue(reason.startswith("check_failed_"))

        def refuse(url):
            raise OSError("could not connect")

        code, _ = pi_recently_ran.decide("checkins", refuse, "postgres://x")
        self.assertEqual(code, pi_recently_ran.RUN)

    def test_missing_url_or_unknown_job_runs(self):
        self.assertEqual(self.decide(url="")[0], pi_recently_ran.RUN)
        self.assertEqual(self.decide(job="nope")[0], pi_recently_ran.RUN)

    def test_main_runs_on_any_error_and_prints_no_secrets(self):
        with patch.dict(
            os.environ, {"DATABASE_URL": "postgres://u:secret@example.invalid/db"}
        ):
            with patch("builtins.print") as out:
                # psycopg2 may or may not be installed; either way this can't connect.
                with patch.object(pi_recently_ran, "decide", side_effect=ImportError):
                    self.assertEqual(pi_recently_ran.main(["checkins"]), 1)
                self.assertNotIn("secret", str(out.call_args))
                self.assertEqual(pi_recently_ran.main([]), 1)


class Record(unittest.TestCase):
    def test_record_never_raises(self):
        class DB:
            def get_cursor(self):
                raise RuntimeError("relation job_heartbeat does not exist")

        self.assertEqual(
            hb.record(DB(), "checkins", NOW, True, "alex"), "failed_RuntimeError"
        )


class Worker(unittest.TestCase):
    """Each real check-in run records one heartbeat; previews record nothing."""

    def run_worker(self, dry_run=False, review="completed", fallback_error=False):
        from unittest.mock import Mock
        from trainer.commands import run_workout_reviews as worker

        env = dict(
            DATABASE_URL="postgresql://example.invalid/test",
            DISCORD_BOT_TOKEN="test",
            DISCORD_CHANNEL_ID="channel",
            DISCORD_ATHLETE_USER_ID="user",
            TRAINER_ATHLETE_ID="alex",
        )
        from unittest.mock import MagicMock

        db = Mock()
        db.get_cursor.return_value = MagicMock()
        cursor = db.get_cursor.return_value.__enter__.return_value
        cursor.fetchone.return_value = {"acquired": True}
        db.get_cursor.return_value.__exit__.return_value = False
        with (
            patch.dict("os.environ", env, clear=True),
            patch("sys.argv", ["worker"] + (["--dry-run"] if dry_run else [])),
            patch.object(worker, "Database", return_value=db),
            patch("trainer.migrate.check"),
            patch.object(worker, "DiscordAPI"),
            patch.object(worker, "tick", return_value={"status": review}),
            patch("trainer.sync_alerts.tick", return_value={"status": "completed"}),
            patch("trainer.bodyweight.tick", return_value={"status": "completed"}),
            patch.object(hb, "record", return_value="recorded") as record,
            patch.object(
                hb,
                "failover_tick",
                side_effect=RuntimeError() if fallback_error else None,
                return_value={"status": "completed"},
            ) as fallback,
            patch("builtins.print"),
        ):
            code = worker.main()
        return code, record, fallback

    def test_real_run_records_success_then_checks_fallback(self):
        code, record, fallback = self.run_worker()
        self.assertEqual(code, 0)
        self.assertEqual(record.call_args.args[1:4:2], ("checkins", True))
        fallback.assert_called_once()

    def test_failed_run_records_failure(self):
        code, record, _ = self.run_worker(review="failed")
        self.assertEqual(code, 1)
        self.assertEqual(record.call_args.args[3], False)

    def test_dry_run_records_nothing(self):
        code, record, fallback = self.run_worker(dry_run=True)
        self.assertEqual(code, 0)
        record.assert_not_called()
        self.assertTrue(fallback.call_args.kwargs["dry_run"])

    def test_fallback_failure_does_not_fail_the_job(self):
        code, record, _ = self.run_worker(fallback_error=True)
        self.assertEqual(code, 0)
        record.assert_called_once()


def row(job, runner, first, last, success):
    return dict(
        job=job, runner=runner, first_run=first, last_run=last, last_success=success
    )


def hours(n):
    return NOW - timedelta(hours=n)


PI_RUNNING = [
    row("checkins", "pi", hours(48), hours(0.2), hours(0.2)),
    row("ingestion", "pi", hours(48), hours(5), hours(5)),
    # GitHub runs from before the Pi was set up are not a takeover.
    row("checkins", "github", hours(400), hours(50), hours(50)),
]
PI_DOWN = [
    row("checkins", "pi", hours(48), hours(1), hours(1)),
    PI_RUNNING[1],
    row("checkins", "github", hours(400), hours(0), hours(0)),
]
PI_BACK = [
    row("checkins", "pi", hours(48), hours(-1), hours(-1)),
    row("ingestion", "pi", hours(48), hours(5), hours(5)),
    row("checkins", "github", hours(400), hours(0), hours(0)),
]


class API:
    channel, user = "chan", "alex"

    def __init__(self, fail=None):
        self.posts, self.fail, self.saves = [], fail, []

    def request(self, method, route, json=None):
        assert self.saves[-1]["alert"]["delivery"] == "attempted"
        if self.fail:
            raise RuntimeError(self.fail)
        self.posts.append(json)
        return {"id": str(len(self.posts))}

    def save(self, state):
        self.saves.append(copy.deepcopy(state))


def observe(state, rows, api, now=NOW):
    state = hb.transition(state, rows, now)
    hb.deliver(state, api, api.save, now, "America/Los_Angeles")
    return state


class Failover(unittest.TestCase):
    def test_no_pi_means_no_state_and_no_alert(self):
        rows = [row("checkins", "github", hours(100), hours(0), hours(0))]
        self.assertIsNone(hb.transition(None, rows, NOW))

    def test_pi_setup_is_silent(self):
        api = API()
        state = observe(None, PI_RUNNING, api)
        self.assertEqual(state["mode"], "pi")
        self.assertIsNone(state["alert"])
        self.assertEqual(api.posts, [])

    def test_takeover_alerts_once_and_pi_back_alerts_once(self):
        api = API()
        state = observe(None, PI_RUNNING, api)
        for _ in range(3):  # several GitHub runs while the Pi is down
            state = observe(state, PI_DOWN, api)
        self.assertEqual(len(api.posts), 1)
        self.assertIn(
            "The Pi missed its runs (check-ins); GitHub took over",
            api.posts[0]["content"],
        )
        self.assertEqual(api.posts[0]["allowed_mentions"]["users"], ["alex"])
        for _ in range(3):
            state = observe(state, PI_BACK, api)
        self.assertEqual(len(api.posts), 2)
        self.assertIn(
            "The Pi is running the trainer's jobs again", api.posts[1]["content"]
        )
        self.assertEqual(api.posts[1]["allowed_mentions"]["users"], [])
        self.assertEqual(state["mode"], "pi")

    def test_a_job_the_pi_never_ran_is_not_a_takeover(self):
        rows = [
            row("checkins", "pi", hours(48), hours(0.2), hours(0.2)),
            row("ingestion", "github", hours(400), hours(0), hours(0)),
        ]
        self.assertEqual(hb.taken_over(rows), [])

    def test_failed_pi_runs_count_from_the_pis_first_run(self):
        rows = [
            row("ingestion", "pi", hours(10), hours(1), None),
            row("ingestion", "github", hours(400), hours(20), hours(20)),
        ]
        self.assertEqual(hb.taken_over(rows), [])
        # When GitHub succeeds after the Pi ran and failed, it's a real takeover.
        rows[1]["last_run"] = hours(0)
        rows[1]["last_success"] = hours(0)
        self.assertEqual(hb.taken_over(rows), ["ingestion"])

    def test_both_pi_and_github_failing_when_pi_ran_on_schedule_is_not_a_takeover(self):
        # Pi ran ingestion on schedule (1h ago) and failed; GitHub also ran and failed.
        rows = [
            row("ingestion", "pi", hours(48), hours(1), hours(20)),
            row("ingestion", "github", hours(400), hours(0), hours(50)),
        ]
        self.assertEqual(hb.taken_over(rows), [])

        # If the Pi actually missed its slot (last_run is stale), GitHub running is a takeover
        # even if GitHub's run did not succeed.
        rows[0]["last_run"] = hours(20)
        self.assertEqual(hb.taken_over(rows), ["ingestion"])

    def test_a_shared_failure_never_ends_an_announced_takeover(self):
        # The Pi keeps failing and GitHub succeeds: a real takeover.
        rows = [
            row("ingestion", "pi", hours(48), hours(1), hours(20)),
            row("ingestion", "github", hours(400), hours(0), hours(0)),
        ]
        state = hb.transition(None, rows, NOW)
        self.assertEqual((state["mode"], state["jobs"]), ("github", ["ingestion"]))
        state["alert"]["delivery"] = "sent"
        # Then GitHub fails too. The Pi still hasn't succeeded, so it isn't "back".
        rows[1]["last_success"] = hours(12)
        after = hb.transition(state, rows, NOW)
        self.assertEqual(
            (after["mode"], after["alert"]["kind"]), ("github", "takeover")
        )
        rows[0]["last_run"] = rows[0]["last_success"] = hours(0)
        after = hb.transition(state, rows, NOW)
        self.assertEqual((after["mode"], after["alert"]["kind"]), ("pi", "back"))

    def test_github_run_while_the_pi_was_on_time_is_not_a_takeover(self):
        checkins = [
            row("checkins", "pi", hours(48), hours(10 / 60), hours(10 / 60)),
            row("checkins", "github", hours(400), hours(0), hours(0)),
        ]
        self.assertEqual(hb.taken_over(checkins), [])
        # 01:30 did the 01:23 slot; GitHub ran at 13:24 before 13:23 was due.
        ingestion = [
            row("ingestion", "pi", hours(48), hours(16.5), hours(16.5)),
            row("ingestion", "github", hours(400), hours(4.6), hours(4.6)),
        ]
        self.assertEqual(hb.taken_over(ingestion), [])
        api = API()
        state = observe(None, PI_RUNNING, api)
        state = observe(state, checkins + ingestion, api)
        self.assertEqual(state["mode"], "pi")
        self.assertEqual(api.posts, [])

    def test_a_pending_takeover_names_every_job_taken_over(self):
        api = API()
        state = observe(None, PI_RUNNING, api, NIGHT)
        state = observe(state, PI_DOWN, api, NIGHT)
        both = PI_DOWN + [row("ingestion", "github", hours(400), hours(0), hours(0))]
        both[1] = row("ingestion", "pi", hours(48), hours(30), hours(30))
        state = observe(state, both, api, NIGHT)
        self.assertEqual(state["alert"]["jobs"], ["checkins", "ingestion"])
        observe(state, both, api)
        self.assertEqual(len(api.posts), 1)
        self.assertIn(
            "(check-ins and Hevy and Apple Health imports)", api.posts[0]["content"]
        )

    def test_quiet_hours_hold_the_alert_and_a_quick_recovery_cancels_it(self):
        api = API()
        state = observe(None, PI_RUNNING, api, NIGHT)
        state = observe(state, PI_DOWN, api, NIGHT)
        self.assertEqual(state["alert"]["delivery"], "pending")
        state = observe(state, PI_BACK, api, NIGHT)
        self.assertIsNone(state["alert"])
        state = observe(state, PI_BACK, api, NOW)
        self.assertEqual(api.posts, [])

    def test_uncertain_post_is_never_retried_and_rate_limit_is(self):
        api = API(fail="discord_http_500")
        state = observe(observe(None, PI_RUNNING, api), PI_DOWN, api)
        self.assertEqual(state["alert"]["delivery"], "uncertain")
        api.fail = None
        observe(state, PI_DOWN, api)
        self.assertEqual(api.posts, [])

        api = API(fail="discord_http_429")
        state = observe(observe(None, PI_RUNNING, api), PI_DOWN, api)
        self.assertEqual(state["alert"]["delivery"], "pending")
        api.fail = None
        state = observe(state, PI_DOWN, api)
        self.assertEqual(len(api.posts), 1)
        self.assertEqual(state["alert"]["delivery"], "sent")


URL = os.environ.get("STATE_STORE_TEST_DATABASE_URL")
MIGRATIONS = ROOT / "src/trainer/migrations"


@unittest.skipUnless(URL, "requires STATE_STORE_TEST_DATABASE_URL (throwaway Postgres)")
class Database(unittest.TestCase):
    """The migration, the skip script's query and the alert against real Postgres."""

    def setUp(self):
        import psycopg2
        from psycopg2.extensions import make_dsn

        from trainer.db import Database

        self.schema = "job_heartbeat_test_" + uuid4().hex[:12]
        admin = psycopg2.connect(URL)
        admin.autocommit = True
        with admin.cursor() as c:
            c.execute(f"CREATE SCHEMA {self.schema}")
            c.execute(f"SET search_path={self.schema}")
            c.execute("CREATE TABLE athlete (athlete_id TEXT PRIMARY KEY)")
            bot_state_sql = MIGRATIONS / "003_add_bot_state.sql"
            if bot_state_sql.exists():
                c.execute(bot_state_sql.read_text())
            else:
                c.execute(
                    "CREATE TABLE IF NOT EXISTS bot_state ("
                    "athlete_id TEXT PRIMARY KEY REFERENCES athlete(athlete_id) ON DELETE CASCADE, "
                    "state JSONB NOT NULL DEFAULT '{}'::jsonb, "
                    "updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW())"
                )
            c.execute("INSERT INTO athlete VALUES ('alex')")
            c.execute(
                "INSERT INTO bot_state (athlete_id,state) VALUES ('alex',%s::jsonb)",
                (json.dumps({"keep": 1}),),
            )
        self.admin = admin
        self.dsn = make_dsn(URL, options=f"-csearch_path={self.schema}")
        self.db = Database(self.dsn)
        self.enterContext(patch.dict(os.environ, {"TRAINER_ATHLETE_ID": "alex"}))
        self.addCleanup(self.cleanup)

    def cleanup(self):
        self.db.close()
        with self.admin.cursor() as c:
            c.execute(f"DROP SCHEMA {self.schema} CASCADE")
        self.admin.close()

    def migrate(self):
        with self.admin.cursor() as c:
            c.execute(f"SET search_path={self.schema}")
            hb_sql = MIGRATIONS / "007_job_heartbeat.sql"
            if not hb_sql.exists():
                hb_sql = MIGRATIONS / "001_initial_schema.sql"
            c.execute(hb_sql.read_text())

    def decide(self, job="checkins"):
        import psycopg2

        return pi_recently_ran.decide(job, psycopg2.connect, self.dsn)[0]

    def add(self, runner, job, age, succeeded=True):
        with self.admin.cursor() as c:
            c.execute(
                f"""INSERT INTO {self.schema}.job_heartbeat
                    (athlete_id, job, runner, started_at, finished_at, succeeded)
                    VALUES ('alex', %s, %s, now() - %s, now() - %s, %s)""",
                (job, runner, age, age, succeeded),
            )

    def test_before_the_migration_the_check_runs_and_recording_is_quiet(self):
        self.assertEqual(self.decide(), pi_recently_ran.RUN)
        self.assertTrue(hb.record(self.db, "checkins", NOW, True).startswith("failed_"))

    def test_skip_check_and_recording(self):
        self.migrate()
        self.assertEqual(self.decide(), pi_recently_ran.RUN)  # never on the Pi
        with patch.dict(os.environ, {"TRAINER_RUNNER": "pi"}):
            self.assertEqual(
                hb.record(self.db, "checkins", datetime.now(UTC), True), "recorded"
            )
        self.assertEqual(self.decide(), pi_recently_ran.SKIP)
        self.assertEqual(self.decide("ingestion"), pi_recently_ran.RUN)
        with self.admin.cursor() as c:
            c.execute(
                f"UPDATE {self.schema}.job_heartbeat SET finished_at = now() - interval '2 hours'"
            )
        self.assertEqual(self.decide(), pi_recently_ran.RUN)  # stale
        # unknown and failed runs never count as the Pi
        self.add("unknown", "checkins", timedelta(minutes=1))
        self.add("pi", "checkins", timedelta(minutes=1), succeeded=False)
        self.assertEqual(self.decide(), pi_recently_ran.RUN)

    def test_alert_fires_once_end_to_end(self):
        self.migrate()
        self.add("pi", "checkins", timedelta(hours=2))
        self.add("github_manual", "checkins", timedelta(minutes=30))
        api = API()

        def tick():
            return hb.failover_tick(self.db, api, now=NOW)

        # Save through the API stub too, so it can check the claim precedes the POST.
        original = hb.deliver

        def spy(state, a, save, *rest):
            return original(state, a, lambda x: (api.save(x), save(x)), *rest)

        with patch.object(hb, "deliver", spy):
            self.assertEqual(tick()["mode"], "pi")  # a hand-started run isn't one
            self.add("github", "checkins", timedelta(minutes=1))
            self.assertEqual(tick()["delivery"], "sent")
            self.assertEqual(tick()["delivery"], "none")
        self.assertEqual(len(api.posts), 1)
        from trainer.state_store import StateStore

        state = StateStore(self.db, "alex").state()
        self.assertEqual(state["keep"], 1)
        self.assertEqual(state[hb.KEY]["mode"], "github")


if __name__ == "__main__":
    unittest.main()
