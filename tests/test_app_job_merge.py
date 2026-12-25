"""Discord job saves keep what the phone app wrote after the job loaded.

The merge rules always run. The store tests need a real Postgres
(STATE_STORE_TEST_DATABASE_URL, see tests/test_state_store.py).
"""

from datetime import datetime, timedelta, timezone
import json
import unittest
from unittest.mock import patch

from tests.test_state_store import PostgresCase
from trainer import bodyweight, food_log_reminder, mobile_api, nutrition
from trainer import post_workout_review, state_store
from trainer.state_store import merge_changes

NOW = datetime(2026, 12, 21, 18, 0, tzinfo=timezone.utc)
DAY = "2026-12-21"


class MergeChangesTests(unittest.TestCase):
    def test_keeps_both_sides_changes(self):
        base = {"outbox": {"a": {"status": "pending"}}, "notes": [1], "cursor": "1"}
        current = {
            "outbox": {"a": {"status": "expired", "answered_in_app": "app:x"}},
            "notes": [1, 2],
            "cursor": "1",
        }
        value = {
            "outbox": {"a": {"status": "pending"}, "b": {"status": "pending"}},
            "notes": [1],
            "cursor": "9",
        }
        self.assertEqual(
            merge_changes(base, current, value),
            {
                "outbox": {
                    "a": {"status": "expired", "answered_in_app": "app:x"},
                    "b": {"status": "pending"},
                },
                "notes": [1, 2],
                "cursor": "9",
            },
        )

    def test_writer_wins_a_conflict_but_a_deletion_never_beats_a_change(self):
        base = {"status": "pending", "old": 1, "gone": 1}
        current = {"status": "expired", "old": 2, "gone": 1}
        value = {"status": "attempted"}
        self.assertEqual(
            merge_changes(base, current, value), {"status": "attempted", "old": 2}
        )

    def test_app_answer_beats_a_pending_or_attempted_entry_and_updates_it(self):
        for status in ("pending", "attempted"):
            with self.subTest(status=status):
                current = {"status": "expired", "answered_in_app": "app:x"}
                value = {"status": status, "attempted_at": "t"}
                self.assertEqual(
                    merge_changes({"status": "pending"}, current, value),
                    {
                        "status": "expired",
                        "attempted_at": "t",
                        "answered_in_app": "app:x",
                    },
                )
                self.assertEqual(value["status"], "expired")

    def test_a_sent_entry_stays_sent_with_the_app_answer(self):
        current = {"status": "expired", "answered_in_app": "app:x"}
        value = {"status": "sent", "message_id": "9001"}
        self.assertEqual(
            merge_changes({"status": "pending"}, current, value),
            {"status": "sent", "message_id": "9001", "answered_in_app": "app:x"},
        )

    def test_lists_append_what_others_added(self):
        self.assertEqual(merge_changes([1], [1, 2], [1, 3]), [1, 3, 2])

    def test_key_created_by_both_merges(self):
        self.assertEqual(
            merge_changes(None, {"app": 1, "cursor": "0"}, {"cursor": "5", "job": 1}),
            {"cursor": "5", "job": 1, "app": 1},
        )


class SendDuring:
    """A Discord API whose send runs `during` (an app write) mid-request."""

    def __init__(self, during):
        self.during, self.sent = during, []

    def send(self, event):
        self.during()
        self.sent.append(event)
        return {"id": "9001", "timestamp": NOW.isoformat()}


class AppJobStoreTests(PostgresCase):
    """Load in the job, write through the app, save from the job: both survive."""

    INITIAL = {
        "keep": {"v": 1},
        "post_workout_review_v1": {
            **post_workout_review.new_state(NOW - timedelta(days=3), "u1", "c1", "5"),
            "sessions": {
                "s1": {
                    "id": "s1",
                    "kind": "run",
                    "local_day": DAY,
                    "end_time": (NOW - timedelta(hours=1)).isoformat(),
                    "timezone": "UTC",
                    "aliases": ["apple_health:run-1"],
                    "review_status": "awaiting_feedback",
                    "feedback": [],
                }
            },
            "outbox": {
                "post:s1": {
                    "status": "pending",
                    "kind": "post",
                    "phase": "post",
                    "session_id": "s1",
                    "proactive": True,
                    "content": "How did it go?",
                }
            },
        },
        bodyweight.KEY: bodyweight.new_state(NOW - timedelta(days=3), "c1", "u1", "5"),
        food_log_reminder.KEY: food_log_reminder.new_state(
            NOW - timedelta(days=3), "u1"
        ),
    }

    def setUp(self):
        super().setUp()
        with self.admin.cursor() as c:
            c.execute(f"SET search_path={self.schema}")
            c.execute(
                "ALTER TABLE athlete ADD COLUMN name TEXT, ADD COLUMN home_tz TEXT, "
                "ADD COLUMN current_tz TEXT, ADD COLUMN unit_pref TEXT"
            )
            c.execute("UPDATE athlete SET home_tz='UTC'")
        settings = patch("trainer.settings.get", return_value=None)
        settings.start()
        self.addCleanup(settings.stop)

    def note(self, client_id="note-0001"):
        return mobile_api.record_food_log(
            self.db,
            "t",
            json.dumps(
                {"client_id": client_id, "text": "Oats and eggs", "local_date": DAY}
            ).encode(),
            now=NOW,
        )

    def outbox_event(self, key):
        return {
            "status": "pending",
            "kind": "reminder",
            "content": "hi",
            "channel_id": "c1",
            "created_at": NOW.isoformat(),
            "expires_at": (NOW + timedelta(hours=2)).isoformat(),
            "nonce": key,
        }

    def test_food_note_survives_job_saves_including_one_inside_deliver(self):
        store = food_log_reminder.ReminderStore(self.db, "t")
        state = store.load()[food_log_reminder.KEY]
        self.note("note-0001")
        state["outbox"]["reminder:2026-12-20"] = self.outbox_event("r20")
        store.save(state)

        api = SendDuring(lambda: self.note("note-0002"))
        result = bodyweight.deliver(
            state, api, store.save, NOW, "UTC", window_open=True, history_after="1"
        )
        self.assertEqual(result["sent"], 1)

        saved = self.state()[food_log_reminder.KEY]
        notes = saved["app_entries"][DAY]
        self.assertEqual(
            [n["message_id"] for n in notes], ["app:note-0001", "app:note-0002"]
        )
        self.assertEqual(saved["outbox"]["reminder:2026-12-20"]["status"], "sent")
        self.assertEqual(saved["outbox"][f"reminder:{DAY}"]["status"], "expired")

    def weigh_in(self, client_id, day):
        return mobile_api.record_bodyweight(
            self.db,
            "t",
            json.dumps(
                {"client_id": client_id, "weight": 180, "unit": "lb", "local_date": day}
            ).encode(),
            now=NOW,
        )

    def reply(self, client_id="reply-0001"):
        return mobile_api.record_checkin_reply(
            self.db,
            "t",
            json.dumps(
                {
                    "client_id": client_id,
                    "session_id": "s1",
                    "phase": "post",
                    "effort_0_10": 6,
                }
            ).encode(),
            now=NOW,
        )

    def test_reminder_answered_in_app_before_the_claim_is_not_sent(self):
        store = food_log_reminder.ReminderStore(self.db, "t")
        state = store.load()[food_log_reminder.KEY]
        self.note("note-0001")
        state["outbox"][f"reminder:{DAY}"] = self.outbox_event("rD")
        api = SendDuring(lambda: None)
        bodyweight.deliver(
            state, api, store.save, NOW, "UTC", window_open=True, history_after="1"
        )
        self.assertEqual(api.sent, [])
        entry = self.state()[food_log_reminder.KEY]["outbox"][f"reminder:{DAY}"]
        self.assertEqual(entry["status"], "expired")
        self.assertEqual(entry["answered_in_app"], "app:note-0001")

    def test_weigh_in_prompt_answered_in_app_before_the_claim_is_not_sent(self):
        store = bodyweight.BodyweightStore(self.db, "t")
        state = store.load()[bodyweight.KEY]
        state["outbox"][f"prompt:{DAY}"] = self.outbox_event("pD")
        store.save(state)
        self.weigh_in("weigh-0001", DAY)
        api = SendDuring(lambda: None)
        bodyweight.deliver(state, api, store.save, NOW, "UTC", window_open=True)
        self.assertEqual(api.sent, [])
        entry = self.state()[bodyweight.KEY]["outbox"][f"prompt:{DAY}"]
        self.assertEqual(entry["status"], "expired")
        self.assertEqual(entry["answered_in_app"], "app:weigh-0001")

    def test_weigh_in_prompt_sent_before_the_app_answer_stays_sent(self):
        store = bodyweight.BodyweightStore(self.db, "t")
        state = store.load()[bodyweight.KEY]
        state["outbox"][f"prompt:{DAY}"] = self.outbox_event("pD")
        api = SendDuring(lambda: self.weigh_in("weigh-0001", DAY))
        bodyweight.deliver(state, api, store.save, NOW, "UTC", window_open=True)
        self.assertEqual(len(api.sent), 1)
        saved = self.state()[bodyweight.KEY]
        self.assertEqual(saved["outbox"][f"prompt:{DAY}"]["status"], "sent")
        self.assertEqual(saved["outbox"][f"prompt:{DAY}"]["message_id"], "9001")
        self.assertEqual(saved["entries"][DAY]["message_id"], "app:weigh-0001")

    def test_checkin_answered_in_app_before_the_claim_is_not_sent(self):
        store = post_workout_review.ReviewStore(self.db, "t")
        state = store.load()[post_workout_review.STATE_KEY]
        self.reply()
        api = SendDuring(lambda: None)
        post_workout_review.deliver(state, api, store, NOW, "UTC")
        self.assertEqual(api.sent, [])
        saved = self.state()[post_workout_review.STATE_KEY]
        self.assertEqual(saved["outbox"]["post:s1"]["status"], "expired")
        self.assertEqual(
            saved["outbox"]["post:s1"]["answered_in_app"], "app:reply-0001"
        )

    def test_checkin_sent_before_the_app_answer_stays_sent(self):
        store = post_workout_review.ReviewStore(self.db, "t")
        state = store.load()[post_workout_review.STATE_KEY]
        api = SendDuring(self.reply)
        post_workout_review.deliver(state, api, store, NOW, "UTC")
        self.assertEqual(len(api.sent), 1)
        saved = self.state()[post_workout_review.STATE_KEY]
        self.assertEqual(saved["outbox"]["post:s1"]["status"], "sent")
        self.assertEqual(saved["outbox"]["post:s1"]["message_id"], "9001")
        self.assertEqual(
            [f["message_id"] for f in saved["sessions"]["s1"]["feedback"]],
            ["app:reply-0001"],
        )

    def test_parsed_note_never_returns_to_pending(self):
        self.note("note-0001")
        store = food_log_reminder.ReminderStore(self.db, "t")
        state = store.load()[food_log_reminder.KEY]
        with self.db.get_cursor() as c:
            self.assertTrue(
                nutrition._mark_app_note_parsed(
                    c,
                    "t",
                    {"discord_message_id": "app:note-0001", "local_date": DAY},
                )
            )
        state["outbox"]["reminder:2026-12-20"] = self.outbox_event("r20")
        store.save(state)
        notes = self.state()[food_log_reminder.KEY]["app_entries"][DAY]
        self.assertEqual(notes[0]["status"], "parsed")

    def test_already_logged_note_is_marked_parsed(self):
        self.note("note-0001")
        with self.admin.cursor() as c:
            c.execute(f"SET search_path={self.schema}")
            c.execute(
                "CREATE TABLE IF NOT EXISTS food_log (athlete_id TEXT, local_date DATE, "
                "discord_message_id TEXT, item_index INTEGER, words TEXT, item TEXT, "
                "amount NUMERIC, nutrients JSONB, tolerance NUMERIC, status TEXT)"
            )
            c.execute(
                "INSERT INTO food_log (athlete_id, local_date, discord_message_id, "
                "item_index, words, item, amount, nutrients, tolerance, status) "
                "VALUES ('t', %s, 'app:note-0001', 0, 'Oats and eggs', 'oats', 1, "
                "'{}'::jsonb, 0.2, 'estimated')",
                (DAY,),
            )
        spec = {
            "local_date": DAY,
            "discord_message_id": "app:note-0001",
            "words": "Oats and eggs",
            "items": [{"item": "oats", "nutrients": {"protein_g": 10, "kcal": 300}}],
        }
        with self.db.get_cursor() as c:
            result = nutrition.log_items(c, "t", spec)
        self.assertEqual(result["status"], "already_logged")
        notes = self.state()[food_log_reminder.KEY]["app_entries"][DAY]
        self.assertEqual(notes[0]["status"], "parsed")

    def test_app_weigh_in_survives_job_saves_including_one_inside_deliver(self):
        store = bodyweight.BodyweightStore(self.db, "t")
        state = store.load()[bodyweight.KEY]
        mobile_api.record_bodyweight(
            self.db,
            "t",
            json.dumps(
                {
                    "client_id": "weigh-0001",
                    "weight": 180,
                    "unit": "lb",
                    "local_date": DAY,
                }
            ).encode(),
            now=NOW,
        )
        state["cursor"] = "6"
        state["outbox"]["prompt:2026-12-20"] = self.outbox_event("p20")
        store.save(state)

        def weigh_in():
            mobile_api.record_bodyweight(
                self.db,
                "t",
                json.dumps(
                    {
                        "client_id": "weigh-0002",
                        "weight": 181,
                        "unit": "lb",
                        "local_date": "2026-12-19",
                    }
                ).encode(),
                now=NOW,
            )

        bodyweight.deliver(
            state, SendDuring(weigh_in), store.save, NOW, "UTC", window_open=True
        )

        saved = self.state()[bodyweight.KEY]
        self.assertEqual(saved["entries"][DAY]["message_id"], "app:weigh-0001")
        self.assertEqual(saved["entries"]["2026-12-19"]["message_id"], "app:weigh-0002")
        self.assertEqual(saved["cursor"], "6")
        self.assertEqual(saved["outbox"]["prompt:2026-12-20"]["status"], "sent")

    def test_app_checkin_reply_survives_a_job_save(self):
        store = post_workout_review.ReviewStore(self.db, "t")
        state = store.load()[post_workout_review.STATE_KEY]
        reply = mobile_api.record_checkin_reply(
            self.db,
            "t",
            json.dumps(
                {
                    "client_id": "reply-0001",
                    "session_id": "s1",
                    "phase": "post",
                    "effort_0_10": 6,
                }
            ).encode(),
            now=NOW,
        )
        self.assertEqual(reply["review_status"], "ready_for_coach_review")
        state["cursor"] = "7"
        state["processed_replies"]["555"] = "s1"
        store.save(state)

        saved = self.state()[post_workout_review.STATE_KEY]
        session = saved["sessions"]["s1"]
        self.assertEqual(session["review_status"], "ready_for_coach_review")
        self.assertEqual(
            [f["message_id"] for f in session["feedback"]], ["app:reply-0001"]
        )
        self.assertEqual(
            saved["processed_replies"], {"app:reply-0001": "s1", "555": "s1"}
        )
        self.assertEqual(saved["outbox"]["post:s1"]["status"], "expired")
        self.assertEqual(saved["cursor"], "7")


class TableAppJobStoreTests(AppJobStoreTests):
    """The same, with check-in sessions also kept in their tables (migration 008)."""

    def prepare(self):
        self.apply_tables_migration()
        with self.db.get_cursor() as c:
            state_store.backfill(c, "t")

    def state(self):
        read = super().state()
        self.assertEqual(read, self.raw())
        return read


class RunsHistoryTests(PostgresCase):
    def setUp(self):
        super().setUp()
        with self.admin.cursor() as c:
            c.execute(f"SET search_path={self.schema}")
            c.execute(
                "ALTER TABLE athlete ADD COLUMN name TEXT, ADD COLUMN home_tz TEXT, "
                "ADD COLUMN current_tz TEXT, ADD COLUMN unit_pref TEXT"
            )
            c.execute(
                "CREATE TABLE workout (athlete_id TEXT, source TEXT, external_id TEXT, "
                "workout_type TEXT, start_time TIMESTAMPTZ, end_time TIMESTAMPTZ, "
                "duration_min NUMERIC, distance_meters NUMERIC, "
                "avg_heart_rate_bpm NUMERIC, effort_score_user NUMERIC, "
                "effort_score_estimated NUMERIC, notes TEXT)"
            )
            rows = []
            for i in range(40):  # recent lifts, each stored twice
                start = NOW - timedelta(hours=i + 1)
                for source in ("opentrainer", "apple_health"):
                    rows.append(
                        (source, f"{source}-lift-{i}", "Strength Training", start)
                    )
            for i in range(5):  # older runs; the newest is also stored twice
                start = NOW - timedelta(days=10 + i)
                rows.append(("apple_health", f"run-{i}", "Running", start))
                if i == 0:
                    rows.append(("strava", "strava-run-0", "Run", start))
            for source, ext, kind, start in rows:
                c.execute(
                    "INSERT INTO workout (athlete_id, source, external_id, workout_type, "
                    "start_time, end_time, duration_min) VALUES ('t',%s,%s,%s,%s,%s,30)",
                    (source, ext, kind, start, start + timedelta(minutes=30)),
                )
        settings = patch("trainer.settings.get", return_value=None)
        settings.start()
        self.addCleanup(settings.stop)

    def test_older_runs_behind_many_lifts_are_returned_once_each(self):
        runs = mobile_api.read_runs_history(self.db, "t", limit=5)["runs"]
        self.assertEqual(len(runs), 5)
        self.assertEqual(
            len({r["start_time"] for r in runs}), 5, "duplicate run returned"
        )
        self.assertEqual(runs[-1]["workout_id"], "run-4")


if __name__ == "__main__":
    unittest.main()
