import copy
from datetime import datetime, timedelta, timezone
import unittest

from trainer import food_log_reminder
from trainer.food_log_reminder import KEY, config, snowflake, tick
from trainer.post_workout_review import STATE_KEY, new_state as review_state

UTC = timezone.utc
ENABLED = {
    "FOOD_LOG_REMINDER_ENABLED": "true",
    "NUTRITION_CHANNEL_ID": "nutrition",
    "DISCORD_CHANNEL_ID": "coach",
}


def at(hour, minute=0, day=14):
    """Pacific clock time on Dec 14, 2026 (PST, UTC-8)."""
    return datetime(2026, 12, day, hour, minute, tzinfo=UTC) + timedelta(hours=8)


class MemoryStore:
    def __init__(self, review=True):
        self.root = {"approved_coaching_weeks": {}, "other_key": {"keep": True}}
        if review:
            self.root[STATE_KEY] = review_state(at(9, day=10), "alex", "coach", "5")
        self.saves = []

    def load(self):
        return copy.deepcopy(self.root)

    def save(self, state):
        self.root[KEY] = copy.deepcopy(state)
        self.saves.append(copy.deepcopy(state))


class FakeAPI:
    channel = "nutrition"
    user = "alex"

    def __init__(self, store=None):
        self.bot_id = None
        self.history = []
        self.sent = []
        self.store = store
        self.fail = None
        self.land_then_fail = False
        self.calls = 0

    def check(self):
        self.calls += 1
        self.bot_id = "bot"

    def messages(self, after):
        self.calls += 1
        return [m for m in self.history if int(m["id"]) > int(after)]

    def _post(self, author, text, when, footer=None):
        # Real Discord IDs grow with time; keep them unique within a millisecond.
        mid = str(int(snowflake(when)) + len(self.history) + 1)
        msg = {
            "id": mid,
            "author": {"id": author},
            "content": text,
            "timestamp": when.isoformat(),
            "embeds": [{"footer": {"text": footer}}] if footer else [],
        }
        self.history.append(msg)
        return msg

    def athlete(self, text, when):
        return self._post("alex", text, when)

    def send(self, event):
        self.calls += 1
        if self.store:  # durable claim must exist before POST
            assert self.store.root[KEY]["outbox"]
            assert any(
                e["status"] == "attempted" and e["nonce"] == event["nonce"]
                for e in self.store.root[KEY]["outbox"].values()
            )
        if self.fail:
            raise self.fail
        message = self._post(
            "bot", event["content"], self.now, "PT review " + event["nonce"]
        )
        self.sent.append(copy.deepcopy(event))
        if self.land_then_fail:  # delivered, but the response was lost
            raise TimeoutError()
        return message


def run(store, api, now, env=None, dry_run=False):
    api.now = now
    return tick(store, api, config(env or ENABLED), now=now, dry_run=dry_run)


class ConfigTests(unittest.TestCase):
    def test_disabled_unless_exactly_true(self):
        for value in (None, "", "false", "1", "yes"):
            env = {**ENABLED, "FOOD_LOG_REMINDER_ENABLED": value}
            self.assertFalse(config(env)["enabled"])
            self.assertEqual(
                tick(MemoryStore(), FakeAPI(), config(env), now=at(20, 50)),
                {"status": "disabled"},
            )
        self.assertTrue(config({"FOOD_LOG_REMINDER_ENABLED": " TRUE "})["enabled"])

    def test_defaults_and_window_bounds(self):
        cfg = config({})
        self.assertEqual(str(cfg["start"]), "20:45:00")
        self.assertEqual(str(cfg["deadline"]), "21:45:00")
        for start, end in (("21:00", "20:00"), ("21:00", "22:30"), ("07:30", "09:00")):
            bad = {"FOOD_LOG_REMINDER_TIME": start, "FOOD_LOG_REMINDER_DEADLINE": end}
            with self.assertRaises(ValueError):
                config({**bad, "FOOD_LOG_REMINDER_ENABLED": "true"})
            # An unused setting never fails the run while the reminder is off.
            self.assertFalse(config(bad)["enabled"])

    def test_missing_channel_is_skipped_without_failing(self):
        env = {**ENABLED, "NUTRITION_CHANNEL_ID": ""}
        store = MemoryStore()
        result = tick(store, None, config(env), now=at(20, 50))
        self.assertEqual(result["status"], "skipped")
        self.assertEqual(store.saves, [])

    def test_coach_channel_is_never_used_as_nutrition(self):
        env = {**ENABLED, "NUTRITION_CHANNEL_ID": "coach"}
        api = FakeAPI()
        result = tick(MemoryStore(), api, config(env), now=at(20, 50))
        self.assertEqual(result["reason"], "same_as_coach_channel")
        self.assertEqual(api.calls, 0)


class ReminderTests(unittest.TestCase):
    def test_once_per_day_inside_the_window(self):
        store = MemoryStore()
        api = FakeAPI(store)
        for now in (at(20, 45), at(21, 0), at(21, 30), at(21, 44)):
            result = run(store, api, now)
            self.assertEqual(result["status"], "completed")
        self.assertEqual(len(api.sent), 1)
        event = api.sent[0]
        self.assertTrue(event["proactive"])
        self.assertIn("Evening food log: drop what you ate today.", event["content"])
        self.assertIn("bread/tortilla size", event["content"])
        self.assertNotIn("\n-", event["content"])
        self.assertLessEqual(len(event["content"]), 200)
        self.assertEqual(
            store.root[KEY]["outbox"]["reminder:2026-12-14"]["status"], "sent"
        )
        self.assertEqual(store.root["other_key"], {"keep": True})
        # The next evening gets its own single reminder.
        run(store, api, at(20, 50, day=15))
        self.assertEqual(len(api.sent), 2)

    def test_nothing_before_or_after_the_window_and_no_catch_up(self):
        store = MemoryStore()
        api = FakeAPI(store)
        for now in (at(8), at(12), at(20, 44), at(21, 45), at(22, 30), at(23, 59)):
            run(store, api, now)
        self.assertEqual(api.sent, [])
        self.assertEqual(api.calls, 0)  # outside the window Discord isn't touched
        run(store, api, at(8, 0, day=15))  # next morning: no catch-up either
        self.assertEqual(api.sent, [])

    def test_late_runner_inside_the_window_still_sends(self):
        store = MemoryStore()
        api = FakeAPI(store)
        run(store, api, at(21, 20))
        self.assertEqual(len(api.sent), 1)

    def test_skipped_when_athlete_already_posted_today(self):
        store = MemoryStore()
        api = FakeAPI(store)
        api.athlete("eggs, toast and a big lunch", at(12))
        result = run(store, api, at(20, 50))
        self.assertTrue(result["skipped_already_posted"])
        self.assertEqual(api.sent, [])

    def test_morning_post_does_not_cancel_the_evening_reminder(self):
        # A morning message is usually yesterday's food or a weigh-in.
        store = MemoryStore()
        api = FakeAPI(store)
        api.athlete("yesterday was soup and a sandwich", at(8))
        api.athlete("182.4 lb", at(11, 59))
        result = run(store, api, at(20, 45))
        self.assertFalse(result["skipped_already_posted"])
        self.assertEqual(len(api.sent), 1)
        run(store, api, at(21, 0))
        self.assertEqual(len(api.sent), 1)

    def test_yesterdays_post_and_bot_messages_do_not_count(self):
        store = MemoryStore()
        api = FakeAPI(store)
        api.athlete("late snack", at(23, 30, day=13))
        api._post("bot", "something", at(12))
        run(store, api, at(20, 50))
        self.assertEqual(len(api.sent), 1)

    def test_post_during_quiet_hold_cancels_the_pending_reminder(self):
        store = MemoryStore()
        store.root[STATE_KEY]["quiet_start"] = 19  # window falls in quiet hours
        api = FakeAPI(store)
        run(store, api, at(20, 50))
        self.assertEqual(api.sent, [])
        api.athlete("lamb curry and rice", at(20, 55))
        run(store, api, at(21, 5))
        self.assertEqual(
            store.root[KEY]["outbox"]["reminder:2026-12-14"]["status"], "expired"
        )
        self.assertEqual(api.sent, [])

    def test_quiet_hours_hold_the_reminder_and_it_lapses_after_the_window(self):
        store = MemoryStore()
        store.root[STATE_KEY]["quiet_start"] = 19
        api = FakeAPI(store)
        for now in (at(20, 45), at(21, 30), at(21, 40)):
            run(store, api, now)
        self.assertEqual(api.sent, [])
        run(store, api, at(21, 50))
        self.assertEqual(
            store.root[KEY]["outbox"]["reminder:2026-12-14"]["status"], "expired"
        )
        run(store, api, at(8, 30, day=15))
        self.assertEqual(api.sent, [])

    def test_retry_after_a_lost_response_never_posts_twice(self):
        store = MemoryStore()
        api = FakeAPI(store)
        api.land_then_fail = True
        result = run(store, api, at(20, 45))
        self.assertEqual(result["status"], "attention_required")
        api.land_then_fail = False
        result = run(store, api, at(21, 0))
        self.assertEqual(len(api.sent), 1)
        self.assertEqual(result["status"], "completed")
        event = store.root[KEY]["outbox"]["reminder:2026-12-14"]
        self.assertEqual(event["status"], "sent")  # reconciled from history
        self.assertEqual(event["message_id"], api.history[-1]["id"])

    def test_send_that_never_landed_stays_uncertain_not_resent(self):
        store = MemoryStore()
        api = FakeAPI(store)
        api.fail = TimeoutError()
        run(store, api, at(20, 45))
        api.fail = None
        for now in (at(21, 0), at(21, 15), at(21, 40)):
            result = run(store, api, now)
            self.assertEqual(result["status"], "attention_required")
        self.assertEqual(api.sent, [])
        # After the window it is settled as unconfirmed: later runs neither
        # resend it nor keep failing, and Discord isn't called for it.
        calls = api.calls
        for now in (at(21, 50), at(23, 0), at(8, 30, day=15)):
            self.assertEqual(run(store, api, now)["status"], "completed")
        self.assertEqual(api.calls, calls)
        event = store.root[KEY]["outbox"]["reminder:2026-12-14"]
        self.assertEqual((event["status"], event["unconfirmed"]), ("expired", True))
        self.assertEqual(api.sent, [])

    def test_rate_limit_is_retried(self):
        store = MemoryStore()
        api = FakeAPI(store)
        api.fail = RuntimeError("discord_http_429")
        run(store, api, at(20, 45))
        api.fail = None
        run(store, api, at(21, 0))
        self.assertEqual(len(api.sent), 1)

    def test_published_location_time_zone(self):
        store = MemoryStore()
        store.root["current_approved_coaching_week"] = "w"
        store.root["approved_coaching_weeks"] = {
            "w": {
                "status": "approved",
                "implementation_state": {
                    "publication_receipt": {
                        "schedule": [{"date": "2026-12-14", "zone": "America/New_York"}]
                    }
                },
            }
        }
        api = FakeAPI(store)
        # 20:50 Eastern is 17:50 Pacific: inside the window only in New York.
        now = datetime(2026, 12, 15, 1, 50, tzinfo=UTC)
        run(store, api, now)
        self.assertEqual(len(api.sent), 1)

    def test_dry_run_writes_and_sends_nothing(self):
        store = MemoryStore()
        api = FakeAPI(store)
        result = run(store, api, at(20, 50), dry_run=True)
        self.assertEqual(result["status"], "dry_run")
        self.assertEqual((store.saves, api.sent), ([], []))

    def test_requires_initialized_review_loop(self):
        result = run(MemoryStore(review=False), FakeAPI(), at(20, 50))
        self.assertEqual(result["status"], "not_initialized")

    def test_snowflake_orders_by_time(self):
        self.assertLess(int(snowflake(at(9))), int(snowflake(at(9, 1))))
        self.assertEqual(
            food_log_reminder.snowflake(datetime(2015, 1, 1, tzinfo=UTC)), "0"
        )


class WorkerTests(unittest.TestCase):
    def test_missing_channel_is_skipped_and_the_run_succeeds(self):
        import json
        from unittest.mock import Mock, patch

        from trainer.commands import run_workout_reviews as worker

        env = dict(
            DATABASE_URL="postgresql://example.invalid/test",
            DISCORD_BOT_TOKEN="test",
            DISCORD_CHANNEL_ID="coach",
            DISCORD_ATHLETE_USER_ID="alex",
            FOOD_LOG_REMINDER_ENABLED="true",
            TRAINER_ATHLETE_ID="alex",
        )
        db = Mock()
        cursor = db.get_cursor.return_value
        cursor.__enter__ = Mock(return_value=Mock())
        cursor.__exit__ = Mock(return_value=False)
        cursor.__enter__.return_value.fetchone.return_value = {"acquired": True}
        ok = {"status": "completed"}
        with (
            patch.dict("os.environ", env, clear=True),
            patch("sys.argv", ["worker"]),
            patch.object(worker, "Database", return_value=db),
            patch("trainer.migrate.check"),
            patch.object(worker, "DiscordAPI") as discord,
            patch.object(worker, "tick", return_value=dict(ok)),
            patch("trainer.sync_alerts.tick", return_value=dict(ok)),
            patch("trainer.bodyweight.tick", return_value=dict(ok)),
            patch("trainer.job_heartbeat.record", return_value=ok),
            patch("trainer.job_heartbeat.failover_tick", return_value=ok),
            patch("builtins.print") as printed,
        ):
            code = worker.main()
        result = json.loads(printed.call_args.args[0])
        self.assertEqual(code, 0)
        self.assertEqual(result["food_log_reminder"]["status"], "skipped")
        discord.assert_called_once()  # only the coach channel's client


if __name__ == "__main__":
    unittest.main()
