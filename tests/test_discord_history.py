"""read-only Discord history search and confirmed attach, on synthetic fixtures."""

import argparse
import contextlib
import copy
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import unittest
from unittest import mock

from trainer import discord_history
from trainer.discord_checkins import STATE_KEY, DiscordAPI
from trainer.feedback_routing import DISCORD_EPOCH_MS
from trainer.commands import discord_history as cli

UTC = timezone.utc
FIXTURE = json.loads(
    (Path(__file__).parent / "fixtures" / "discord_history_messages.json").read_text()
)
CHANNEL, ATHLETE = FIXTURE["channel_id"], FIXTURE["athlete_id"]
NOW = datetime(2026, 11, 28, 18, 0, tzinfo=UTC)
SINCE = datetime(2026, 11, 21, tzinfo=UTC)


def by_text(fragment):
    return next(m for m in FIXTURE["messages"] if fragment in m["content"])


class RecordedDiscord(DiscordAPI):
    """The real client with HTTP replaced by the recorded fixture; logs every call."""

    def __init__(self, messages=None):
        super().__init__("synthetic-token", CHANNEL, ATHLETE)
        self.messages_by_id = {
            m["id"]: m for m in (messages or copy.deepcopy(FIXTURE["messages"]))
        }
        self.calls = []

    def request(self, method, route, **kwargs):
        self.calls.append((method, route, kwargs.get("params")))
        if method != "GET":
            raise AssertionError("history search must not write to Discord")
        base = f"/channels/{CHANNEL}/messages"
        if route == base:
            after = int(kwargs["params"]["after"])
            limit = kwargs["params"]["limit"]
            newer = sorted(
                (m for m in self.messages_by_id.values() if int(m["id"]) > after),
                key=lambda m: int(m["id"]),
            )
            # Discord returns the page newest-first.
            return list(reversed(newer[:limit]))
        if route.startswith(base + "/"):
            mid = route.rsplit("/", 1)[1]
            if mid not in self.messages_by_id:
                raise RuntimeError("discord_http_404")
            return copy.deepcopy(self.messages_by_id[mid])
        if route == "/users/@me":
            return {"id": FIXTURE["bot_id"]}
        if route == f"/channels/{CHANNEL}":
            return {"id": CHANNEL, "type": 0}
        raise RuntimeError("discord_http_404")


def state():
    return {
        "user_id": ATHLETE,
        "channel_id": CHANNEL,
        "sessions": {
            "lift24": {
                "id": "lift24",
                "kind": "lift",
                "local_day": "2026-11-24",
                "timezone": "America/Los_Angeles",
                "feedback": [],
                "review_status": "awaiting_post_workout_feedback",
            },
            "run27": {
                "id": "run27",
                "kind": "run",
                "planned_kind": "run",
                "local_day": "2026-11-27",
                "timezone": "America/Los_Angeles",
                "feedback": [],
                "review_status": "awaiting_post_workout_feedback",
            },
        },
        "outbox": {},
        "processed_replies": {},
    }


class SearchTests(unittest.TestCase):
    def setUp(self):
        self.api = RecordedDiscord()
        self.discord = discord_history.ReadOnlyDiscord(self.api)
        self.state = state()

    def search(self, **kw):
        kw.setdefault("keywords", ["shoulder"])
        return discord_history.search(
            self.discord, self.state, kw.pop("since", SINCE), kw.pop("until", NOW), **kw
        )

    def test_finds_athlete_messages_for_a_gap_with_attach_proposals(self):
        result = self.search()
        texts = [r["text"] for r in result["results"]]
        self.assertEqual(
            texts,
            [by_text("swapped bench")["content"], by_text("shoulder fine")["content"]],
        )
        self.assertEqual(result["status"], "read_only_search")
        self.assertEqual(result["messages_scanned"], len(FIXTURE["messages"]))
        first, second = result["results"]
        self.assertEqual(first["matched"], ["shoulder"])
        self.assertEqual(first["author"], "athlete")
        # Same local day (Pacific evening) and the next morning both propose the lift.
        self.assertEqual([p["session_id"] for p in first["proposals"]], ["lift24"])
        self.assertEqual([p["session_id"] for p in second["proposals"]], ["lift24"])
        self.assertIn("Tuesday", first["proposals"][0]["session"])
        self.assertIn("nothing is saved", result["note"])

    def test_any_keyword_matches_and_no_keywords_lists_everything(self):
        result = self.search(keywords=["knee", "swapped"])
        self.assertEqual(
            [r["matched"] for r in result["results"]], [["swapped"], ["knee"]]
        )
        self.assertEqual(
            [p["session_id"] for p in result["results"][1]["proposals"]], ["run27"]
        )
        everything = self.search(keywords=[])
        self.assertEqual(everything["matches"], 5)  # athlete messages only

    def test_other_members_and_bot_only_with_include_bot(self):
        self.assertNotIn(
            "other", {r["author"] for r in self.search(keywords=[])["results"]}
        )
        result = self.search(keywords=["shoulder", "check-in"], include_bot=True)
        others = [r for r in result["results"] if r["author"] == "other"]
        self.assertEqual(len(others), 2)
        self.assertTrue(all("proposals" not in r for r in others))

    def test_search_is_read_only(self):
        before = copy.deepcopy(self.state)
        self.search(keywords=[])
        self.assertEqual(self.state, before)
        self.assertTrue(self.api.calls)
        self.assertEqual({c[0] for c in self.api.calls}, {"GET"})

    def test_search_reads_only_the_trainer_channel(self):
        self.search()
        self.assertTrue(
            all(c[1] == f"/channels/{CHANNEL}/messages" for c in self.api.calls)
        )
        for route in (
            "/channels/123/messages",
            f"/channels/{CHANNEL}0/messages",
            "/guilds/1/messages/search",
        ):
            with self.assertRaisesRegex(PermissionError, "channel_scope"):
                self.discord.get(route)

    def test_date_window_is_respected(self):
        result = self.search(
            keywords=[],
            since=datetime(2026, 11, 25, 15, 0, tzinfo=UTC),
            until=datetime(2026, 11, 26, 3, 0, tzinfo=UTC),
        )
        self.assertEqual(
            [r["text"] for r in result["results"]],
            [by_text("shoulder fine")["content"]],
        )

    def test_already_attached_messages_are_marked_not_proposed(self):
        mid = by_text("swapped bench")["id"]
        self.state["processed_replies"][mid] = "lift24"
        hit = self.search()["results"][0]
        self.assertEqual(hit["already_attached_to"], "lift24")
        self.assertEqual(hit["worker_status"], "attached")
        self.assertNotIn("proposals", hit)

    def test_parked_notes_are_proposed_and_control_messages_are_not(self):
        swapped, fine = by_text("swapped bench")["id"], by_text("shoulder fine")["id"]
        for value, status, proposed in (
            ("unassigned", "unassigned_note", True),
            ("held:q1", "held_for_clarification", True),
            ("clarify_answer", "control_message", False),
            ("undo", "control_message", False),
        ):
            with self.subTest(value):
                self.state["processed_replies"] = {swapped: value, fine: "lift24"}
                hit = self.search()["results"][0]
                self.assertEqual(hit["worker_status"], status)
                self.assertNotIn("already_attached_to", hit)
                self.assertEqual("proposals" in hit, proposed)

    def test_reply_to_a_check_in_proposes_that_session_first(self):
        knee = self.api.messages_by_id[by_text("knee a bit stiff")["id"]]
        knee["message_reference"] = {"message_id": "555"}
        self.state["outbox"]["post:lift24"] = {
            "session_id": "lift24",
            "message_id": "555",
        }
        hit = self.search(keywords=["knee"])["results"][0]
        self.assertEqual(
            [p["session_id"] for p in hit["proposals"]], ["lift24", "run27"]
        )
        self.assertEqual(hit["reply_to"], "555")

    def test_keywords_starting_with_punctuation_match(self):
        dinner = by_text("dinner plans")
        mid = str(int(dinner["id"]) + 1)
        self.api.messages_by_id[mid] = {
            **dinner,
            "id": mid,
            "content": "Synthetic: #rpe 8 tonight",
        }
        result = self.search(keywords=["#rpe"])
        self.assertEqual([r["matched"] for r in result["results"]], [["#rpe"]])

    def test_pages_through_long_history_and_flags_truncation(self):
        filler = []
        start = datetime(2026, 11, 21, 12, tzinfo=UTC)
        for i in range(250):
            at = start + timedelta(minutes=i)
            filler.append(
                {
                    "id": str((int(at.timestamp() * 1000) - DISCORD_EPOCH_MS) << 22),
                    "channel_id": CHANNEL,
                    "type": 0,
                    "timestamp": at.isoformat(),
                    "author": {"id": ATHLETE},
                    "content": f"Synthetic filler {i}",
                }
            )
        self.api.messages_by_id.update({m["id"]: m for m in filler})
        result = self.search(keywords=["shoulder"])
        self.assertEqual(result["messages_scanned"], 257)
        self.assertFalse(result["truncated"])
        self.assertEqual(result["matches"], 2)
        with mock.patch.object(discord_history, "MAX_PAGES", 2):
            self.assertTrue(self.search(keywords=[])["truncated"])

    def test_limits(self):
        with self.assertRaisesRegex(ValueError, "query_limit_out_of_range"):
            self.search(since=NOW - timedelta(days=91))
        with self.assertRaisesRegex(ValueError, "range_invalid"):
            self.search(since=NOW, until=NOW)
        with self.assertRaisesRegex(ValueError, "query_limit_out_of_range"):
            self.search(limit=0)
        limited = self.search(keywords=[], limit=2)
        self.assertEqual(len(limited["results"]), 2)
        self.assertTrue(limited["results_truncated"])
        self.assertEqual(limited["results"][-1]["text"], by_text("knee")["content"])
        self.assertFalse(self.search(keywords=[])["results_truncated"])


class AttachTests(unittest.TestCase):
    def setUp(self):
        self.state = state()
        self.msg = by_text("shoulder fine")

    def test_attach_saves_feedback_like_a_reply(self):
        saved = discord_history.attach(self.state, self.msg, "lift24", NOW)
        session = self.state["sessions"]["lift24"]
        (feedback,) = session["feedback"]
        self.assertEqual(feedback["text"], self.msg["content"])
        self.assertEqual(feedback["effort_0_10"], 7.0)
        self.assertEqual(feedback["routing"], "history_search_confirmed")
        self.assertEqual(feedback["phase"], "post")
        self.assertEqual(feedback["message_at"], "2026-11-25T15:05:00+00:00")
        self.assertEqual(feedback["symptom_assessment"], "self_report_requires_review")
        self.assertEqual(session["review_status"], "ready_for_coach_review")
        self.assertEqual(self.state["processed_replies"][self.msg["id"]], "lift24")
        self.assertEqual(saved["session_id"], "lift24")

    def test_attach_refuses_unsafe_or_duplicate_input(self):
        discord_history.attach(self.state, self.msg, "lift24", NOW)
        cases = [
            (self.msg, "lift24", "post", "already_attached"),
            (by_text("swapped bench"), "nope", "post", "session_unknown"),
            (by_text("swapped bench"), "lift24", "chat", "phase_invalid"),
            (by_text("Synthetic check-in"), "lift24", "post", "not_athlete"),
            (by_text("unrelated shoulder"), "lift24", "post", "not_athlete"),
        ]
        for msg, sid, phase, reason in cases:
            with self.subTest(reason):
                before = copy.deepcopy(self.state)
                with self.assertRaisesRegex(ValueError, reason):
                    discord_history.attach(self.state, msg, sid, NOW, phase)
                self.assertEqual(self.state, before)

    def test_attach_recovers_a_parked_note_once(self):
        mid = self.msg["id"]
        self.state["processed_replies"][mid] = "held:q1"
        self.state["plain_feedback"] = {
            "auto": [],
            "questions": {"q1": {"status": "open", "held": [mid]}},
            "unassigned": {mid: {"text": "x", "reason": "awaiting_clarification"}},
        }
        discord_history.attach(self.state, self.msg, "lift24", NOW)
        self.assertEqual(self.state["processed_replies"][mid], "lift24")
        # Gone from the routing queue, so answering the question can't re-attach it.
        self.assertEqual(self.state["plain_feedback"]["unassigned"], {})
        self.assertEqual(len(self.state["sessions"]["lift24"]["feedback"]), 1)

    def test_control_messages_cannot_be_attached(self):
        self.state["processed_replies"][self.msg["id"]] = "clarify_answer"
        with self.assertRaisesRegex(ValueError, "already_attached"):
            discord_history.attach(self.state, self.msg, "lift24", NOW)

    def test_message_lookup_stays_in_the_trainer_channel(self):
        api = RecordedDiscord()
        discord = discord_history.ReadOnlyDiscord(api)
        self.assertEqual(discord.message(self.msg["id"])["id"], self.msg["id"])
        with self.assertRaisesRegex(ValueError, "id_invalid"):
            discord.message("../../guilds/1")
        api.messages_by_id[self.msg["id"]]["channel_id"] = "123"
        with self.assertRaisesRegex(PermissionError, "channel_scope"):
            discord.message(self.msg["id"])


class MemoryStore:
    def __init__(self):
        self.root = {STATE_KEY: state()}
        self.saves = 0

    def load(self):
        return copy.deepcopy(self.root)

    def save_locked(self, change):
        root = copy.deepcopy(self.root)
        change(root[STATE_KEY])
        self.root = root
        self.saves += 1


class FakeCursor:
    def __init__(self, db):
        self.db, self.rowcount = db, 1

    def execute(self, sql, params=()):
        self.db.log.append(sql.split()[0] + (" advisory" if "advisory" in sql else ""))
        self.db.last = sql
        if sql.startswith("UPDATE"):
            self.db.written = json.loads(params[1])

    def fetchone(self):
        if "advisory" in self.db.last:
            return {"acquired": self.db.free}
        return {"state": {STATE_KEY: state()}}


class FakeDB:
    def __init__(self, free=True):
        self.free, self.log, self.written, self.transactions = free, [], None, 0

    @contextlib.contextmanager
    def get_cursor(self):
        self.transactions += 1
        yield FakeCursor(self)


class StoreLockTests(unittest.TestCase):
    def change(self, s):
        s["processed_replies"]["m"] = "lift24"

    def test_write_happens_in_one_row_locked_transaction_with_worker_lock(self):
        db = FakeDB()
        cli.Store(db, "alex").save_locked(self.change)
        self.assertEqual(db.transactions, 1)
        self.assertEqual(db.log, ["SELECT", "SELECT advisory", "UPDATE"])
        self.assertEqual(db.written["processed_replies"], {"m": "lift24"})

    def test_worker_running_writes_nothing(self):
        db = FakeDB(free=False)
        with self.assertRaisesRegex(RuntimeError, "already_running"):
            cli.Store(db, "alex").save_locked(self.change)
        self.assertNotIn("UPDATE", db.log)
        self.assertIsNone(db.written)


class CliTests(unittest.TestCase):
    def setUp(self):
        self.discord = discord_history.ReadOnlyDiscord(RecordedDiscord())
        self.store = MemoryStore()
        self.mid = by_text("shoulder fine")["id"]

    def attach_args(self, confirm):
        return argparse.Namespace(
            message_id=self.mid, session="lift24", phase="post", confirm=confirm
        )

    def test_attach_without_confirm_only_previews(self):
        result = cli.run_attach(self.discord, self.store, self.attach_args(False), NOW)
        self.assertEqual(result["status"], "preview_not_saved")
        self.assertEqual(result["would_attach"]["session_id"], "lift24")
        self.assertEqual(self.store.saves, 0)
        self.assertEqual(self.store.root[STATE_KEY], state())

    def test_attach_with_confirm_saves_once(self):
        result = cli.run_attach(self.discord, self.store, self.attach_args(True), NOW)
        self.assertEqual(result["status"], "attached")
        self.assertEqual(self.store.saves, 1)
        saved = self.store.root[STATE_KEY]
        self.assertEqual(saved["processed_replies"], {self.mid: "lift24"})
        with self.assertRaisesRegex(ValueError, "already_attached"):
            cli.run_attach(self.discord, self.store, self.attach_args(True), NOW)
        self.assertEqual(self.store.saves, 1)

    def test_search_command_hides_text_on_request(self):
        args = cli.parser().parse_args(
            ["search", "--since", "2026-11-21", "--keyword", "shoulder", "--no-text"]
        )
        result = cli.run_search(self.discord, self.store.load()[STATE_KEY], args, NOW)
        self.assertEqual(result["matches"], 2)
        self.assertTrue(all("text" not in r for r in result["results"]))

    def test_until_day_is_inclusive(self):
        args = cli.parser().parse_args(
            ["search", "--since", "2026-11-25", "--until", "2026-11-25"]
        )
        since, until = cli.window(args, NOW)
        self.assertEqual(until - since, timedelta(days=1))

    def test_no_channel_option_exists(self):
        with self.assertRaises(SystemExit), mock.patch("sys.stderr"):
            cli.parser().parse_args(["search", "--channel", "123"])

    def test_fixture_is_synthetic(self):
        self.assertIn("Synthetic", FIXTURE["note"])
        for m in FIXTURE["messages"]:
            self.assertTrue(m["content"].startswith("Synthetic"))
            self.assertEqual(m["channel_id"], CHANNEL)


if __name__ == "__main__":
    unittest.main()
