import copy
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import hashlib
import unittest

from trainer import bodyweight
from trainer.bodyweight import (
    KEY,
    DEFAULT_TARGET,
    classify,
    config,
    is_weight_message,
    parse_weight,
    seven_day_average,
    smoothed_trend,
    t95,
    tick,
    trend,
)
from trainer.post_workout_review import STATE_KEY, new_state as review_state
from tests.test_trainer_queries import FakeDB
from trainer.trainer_queries import TrainerQueries

UTC = timezone.utc
ZONE = "America/Los_Angeles"
# Friday 2026-11-27 07:35 Pacific (PST, UTC-8)
MORNING = datetime(2026, 11, 27, 15, 35, tzinfo=UTC)
ENABLED = {"BODYWEIGHT_PROMPT_ENABLED": "true"}


def at(hour, minute=0, day=27):
    return datetime(2026, 11, day, hour, minute, tzinfo=UTC) + timedelta(
        hours=8
    )  # Pacific clock time


class MemoryStore:
    def __init__(self, bw=None, review=True):
        self.root = {"approved_coaching_weeks": {}, "other_key": {"keep": True}}
        if review:
            self.root[STATE_KEY] = review_state(
                MORNING - timedelta(days=3), "alex", "channel", "5"
            )
        if bw is not None:
            self.root[KEY] = copy.deepcopy(bw)
        self.saves = []

    def load(self):
        return copy.deepcopy(self.root)

    def save(self, state):
        self.root[KEY] = copy.deepcopy(state)
        self.saves.append(copy.deepcopy(state))


class FakeAPI:
    channel = "channel"
    user = "alex"

    def __init__(self, store=None):
        self.bot_id = None
        self.history = []
        self.sent = []
        self.store = store
        self.fail = None

    def check(self):
        self.bot_id = "bot"

    def messages(self, after):
        return [m for m in self.history if int(m["id"]) > int(after)]

    def send(self, event):
        if self.store:  # durable claim must exist before POST
            assert any(
                e["status"] == "attempted" and e["nonce"] == event["nonce"]
                for e in self.store.root[KEY]["outbox"].values()
            )
        if self.fail:
            raise self.fail
        message = {
            "id": str(1000 + len(self.history)),
            "author": {"id": "bot", "bot": True},
            "timestamp": MORNING.isoformat(),
            "content": event["content"],
            "embeds": [{"footer": {"text": "PT review " + event["nonce"]}}],
        }
        self.history.append(message)
        self.sent.append(copy.deepcopy(event))
        return message

    def athlete(self, mid, text, parent=None, when=MORNING):
        msg = {
            "id": str(mid),
            "author": {"id": "alex"},
            "content": text,
            "timestamp": when.isoformat(),
        }
        if parent:
            msg["message_reference"] = {"message_id": str(parent)}
        self.history.append(msg)
        return msg


class ParsingTests(unittest.TestCase):
    def test_plain_numbers_and_units(self):
        self.assertEqual(parse_weight("185.4")["weight_lb"], 185.4)
        self.assertTrue(parse_weight("185.4")["unit_assumed"])
        self.assertEqual(parse_weight("185 lbs")["weight_lb"], 185.0)
        self.assertEqual(parse_weight(" 185.4lb. ")["weight_lb"], 185.4)
        self.assertEqual(parse_weight("186 pounds")["unit_entered"], "lb")
        kg = parse_weight("84 kg")
        self.assertEqual(
            (kg["unit_entered"], kg["weight_kg"], kg["weight_lb"]), ("kg", 84.0, 185.2)
        )
        self.assertEqual(parse_weight("84.2kgs")["unit_entered"], "kg")

    def test_garbage_and_implausible_values_rejected(self):
        for text in (
            "",
            "abc",
            "7",
            "7/10",
            "8.5",
            "60",
            "1854",
            "500 lb",
            "20 kg",
            "250 kg",
            "185.456",
            "185,4",
            "-185",
            "lb",
            None,
        ):
            self.assertIsNone(parse_weight(text), text)

    def test_workout_feedback_is_never_a_plain_weigh_in(self):
        for text in (
            "Effort 7, knee fine",
            "Bench 185 x 5 felt heavy",
            "did 185 for 3 sets",
            "effort 6/10 ankle 2/10",
            "ran 30 min",
            "185 x 5",
            "RPE 8",
            "knee 3 out of 10 after 185 squats",
            "7",
            "10/10",
        ):
            self.assertFalse(is_weight_message(text), text)

    def test_reply_to_prompt_allows_a_few_words_but_one_number(self):
        self.assertEqual(
            parse_weight("185.4 this morning", reply_to_prompt=True)["weight_lb"], 185.4
        )
        self.assertEqual(
            parse_weight("about 84 kg today", reply_to_prompt=True)["unit_entered"],
            "kg",
        )
        # weigh-in words are fine anywhere; other words only in a prompt reply.
        self.assertEqual(parse_weight("185.4 this morning")["weight_lb"], 185.4)
        self.assertIsNone(parse_weight("185 after coffee"))
        self.assertEqual(
            parse_weight("185 after coffee", reply_to_prompt=True)["weight_lb"], 185.0
        )
        self.assertIsNone(parse_weight("185 or 186", reply_to_prompt=True))
        self.assertIsNone(parse_weight("no scale today", reply_to_prompt=True))
        self.assertIsNone(parse_weight("x" * 70 + " 185", reply_to_prompt=True))

    def test_weigh_ins_in_own_words_from_the_audit(self):
        # real messages that were dropped or filed as workout feedback.
        for text, lb in (
            ("Weighed in at 198.1lbs this morning", 198.1),
            ("195.5 this morning!", 195.5),
            ("194.3lbs this morning!", 194.3),
            ("196.1lbs today!", 196.1),
            ("197 pounds this morning!", 197.0),
        ):
            self.assertTrue(is_weight_message(text), text)
            self.assertEqual(parse_weight(text)["weight_lb"], lb, text)

    def test_weigh_in_words_punctuation_and_emoji(self):
        for text, lb in (
            ("my weight today is 196", 196.0),
            ("~196 lbs this morning \U0001f4aa\U0001f3fd", 196.0),
            ("196.4 this morning :muscle:", 196.4),
            ("196 today <:flex:123456789012345678>", 196.0),
            ("I\u2019m 196 this morning", 196.0),
            ("Weight: 84 kg", 185.2),
            ("weigh-in: one ninety six point two this morning", 196.2),
            ("on the scale this morning: 196", 196.0),
        ):
            self.assertEqual(parse_weight(text)["weight_lb"], lb, text)

    def test_numbers_that_are_not_body_weights_never_match(self):
        for text in (
            "5/10",
            "effort 5/10 today",
            "5/10 this morning",
            "pain 1 out of 10 this morning",
            "1 out of 10",
            "3x10 today",
            "185 x 5 this morning",
            "100 reps today",
            "10 reps",
            "45 minutes today",
            "120 min this morning",
            "90 mins today",
            "1:30:00 today",
            "ran 120 today",
            "squatted 185 lbs today",
            "HR 150 this morning",
            "150 bpm today",
            "100% today",
            "yesterday 196",
            "-196 today",
            "196 or 197 this morning",
        ):
            self.assertFalse(is_weight_message(text), text)
            self.assertIsNone(bodyweight.mixed_weight(text), text)

    def test_mixed_message_finds_one_weigh_in_part(self):
        for text, lb in (
            ("196 and the run felt great", 196.0),
            ("195.5 this morning! Run felt great", 195.5),
            ("Ran 45 min, knee fine. 196 lbs this morning", 196.0),
            ("one ninety six and the walk was easy", 196.0),
        ):
            self.assertFalse(is_weight_message(text), text)
            self.assertEqual(bodyweight.mixed_weight(text)["weight_lb"], lb, text)
        for text in (
            "196, 197",
            "effort 5/10, knee fine",
            "Bench 185 x 5, felt heavy",
            "196",
            "185 after coffee",
        ):
            self.assertIsNone(bodyweight.mixed_weight(text), text)

    def test_spelled_out_weights_read_like_digits(self):
        for text, lb in (
            ("one eighty five point four", 185.4),
            ("One Eighty-Five point four.", 185.4),
            ("one hundred eighty-five pounds", 185.0),
            ("one hundred and eighty five lbs", 185.0),
            ("a hundred and eighty five point four", 185.4),
            ("one twelve", 112.0),
            ("one ninety", 190.0),
            ("two hundred", 200.0),
            ("one eighty-six point zero", 186.0),
        ):
            parsed = parse_weight(text)
            self.assertIsNotNone(parsed, text)
            self.assertEqual(parsed["weight_lb"], lb, text)
        self.assertEqual(
            parse_weight("one eighty five point four five")["value_entered"], 185.45
        )
        kg = parse_weight("eighty four kilos")
        self.assertEqual((kg["unit_entered"], kg["weight_kg"]), ("kg", 84.0))
        self.assertTrue(parse_weight("one eighty five")["unit_assumed"])

    def test_spelled_out_weight_in_a_reply(self):
        self.assertEqual(
            parse_weight(
                "one eighty five point four this morning", reply_to_prompt=True
            )["weight_lb"],
            185.4,
        )
        self.assertEqual(
            parse_weight("about eighty four kg today", reply_to_prompt=True)[
                "unit_entered"
            ],
            "kg",
        )
        for text in (
            "one eighty five or one eighty six",
            "185 after one coffee",
            "one eighty five and six",
            "five and six",
            "one hundred and eighty five pounds, weighed right after breakfast",
        ):
            self.assertIsNone(parse_weight(text, reply_to_prompt=True), text)

    def test_spelled_out_feedback_is_never_a_weigh_in(self):
        for text in (
            "effort five, knee fine",
            "seven",
            "five",
            "ten out of ten",
            "ran thirty min",
            "bench one eighty five for five",
            "someone said it was fine",
            "one more set",
            "point five",
            "one eighty five point",
            "one hundred hundred",
            "eight nine",
            "nine-eight",
            "one eight five",
            "one eighty five point six seven eight",
            "nine hundred",
        ):
            self.assertFalse(is_weight_message(text), text)
        for text in ("effort five, knee fine", "felt like a seven", "nine hundred"):
            self.assertIsNone(parse_weight(text, reply_to_prompt=True), text)


class ConfigTests(unittest.TestCase):
    def test_disabled_by_default(self):
        self.assertFalse(config({})["enabled"])
        self.assertFalse(config({"BODYWEIGHT_PROMPT_ENABLED": "yes"})["enabled"])
        self.assertTrue(config(ENABLED)["enabled"])
        self.assertEqual(str(config({})["prompt_time"]), "07:30:00")

    def test_window_must_be_morning(self):
        for env in (
            {"BODYWEIGHT_PROMPT_TIME": "23:00"},
            {"BODYWEIGHT_PROMPT_TIME": "9:00", "BODYWEIGHT_PROMPT_DEADLINE": "8:00"},
            {"BODYWEIGHT_PROMPT_TIME": "soon"},
        ):
            with self.assertRaises(ValueError):
                config(env)

    def test_disabled_tick_reads_and_writes_nothing(self):
        store = MemoryStore()
        store.load = None  # would fail if touched
        api = FakeAPI()
        api.messages = None
        self.assertEqual(
            tick(store, api, config({}), now=MORNING), {"status": "disabled"}
        )
        self.assertEqual(api.sent, [])


class PromptTests(unittest.TestCase):
    def run_at(self, store, api, now, cfg=None):
        return tick(store, api, cfg or config(ENABLED), now=now)

    def test_once_per_day_across_quarter_hour_runs(self):
        store = MemoryStore()
        api = FakeAPI(store)
        for minute in (35, 50):
            self.run_at(store, api, at(7, minute))
        self.run_at(store, api, at(8, 5))
        self.run_at(store, api, at(10, 20))
        prompts = [e for e in api.sent if e["kind"] == "prompt"]
        self.assertEqual(len(prompts), 1)
        self.assertTrue(prompts[0]["proactive"])
        self.assertIn("Morning weigh-in?", prompts[0]["content"])
        self.assertEqual(store.root["other_key"], {"keep": True})
        # Next morning gets its own single prompt.
        self.run_at(store, api, at(7, 40, day=28))
        self.assertEqual(len([e for e in api.sent if e["kind"] == "prompt"]), 2)

    def test_no_prompt_outside_window_or_late_catch_up(self):
        store = MemoryStore()
        api = FakeAPI(store)
        for now in (at(6, 0), at(7, 29), at(10, 30), at(14), at(22, 30), at(23, 59)):
            self.run_at(store, api, now)
        self.assertEqual(api.sent, [])

    def test_quiet_hours_block_acks_overnight_but_not_the_requested_window(self):
        store = MemoryStore()
        api = FakeAPI(store)
        api.athlete(10, "185.2", when=at(23, 0, day=26))
        self.run_at(store, api, at(23, 5, day=26))
        self.assertEqual(api.sent, [])  # ack deferred during quiet hours
        self.assertIn("2026-11-26", store.root[KEY]["entries"])  # but recorded
        self.run_at(
            store, api, at(7, 35)
        )  # 07:35 is quiet, but inside the requested morning window
        kinds = [e["kind"] for e in api.sent]
        self.assertEqual(kinds, ["ack", "prompt"])
        self.assertTrue(bodyweight.in_quiet_hours(ZONE, at(7, 35)))

    def test_strict_quiet_hours_when_prompt_time_is_after_quiet_end(self):
        store = MemoryStore()
        api = FakeAPI(store)
        cfg = config({**ENABLED, "BODYWEIGHT_PROMPT_TIME": "08:00"})
        self.run_at(store, api, at(7, 50), cfg)
        self.assertEqual(api.sent, [])
        self.run_at(store, api, at(8, 5), cfg)
        self.assertEqual(len(api.sent), 1)

    def test_skips_prompt_if_already_logged_today(self):
        store = MemoryStore()
        api = FakeAPI(store)
        api.athlete(10, "185", when=at(7, 0))
        self.run_at(store, api, at(7, 40))
        self.assertEqual([e["kind"] for e in api.sent], ["ack"])

    def test_uncertain_send_is_never_blindly_resent(self):
        store = MemoryStore()
        api = FakeAPI(store)
        api.fail = TimeoutError()
        result = self.run_at(store, api, at(7, 35))
        self.assertEqual(result["status"], "attention_required")
        api.fail = None
        self.run_at(store, api, at(7, 50))
        self.assertEqual(api.sent, [])
        self.assertEqual(
            store.root[KEY]["outbox"]["prompt:2026-11-27"]["status"], "uncertain"
        )

    def test_rate_limit_is_retried(self):
        store = MemoryStore()
        api = FakeAPI(store)
        api.fail = RuntimeError("discord_http_429")
        self.run_at(store, api, at(7, 35))
        api.fail = None
        self.run_at(store, api, at(7, 50))
        self.assertEqual(len(api.sent), 1)

    def test_dry_run_writes_and_sends_nothing(self):
        store = MemoryStore()
        api = FakeAPI(store)
        api.athlete(10, "185")
        result = tick(store, api, config(ENABLED), now=at(7, 35), dry_run=True)
        self.assertEqual(result["status"], "dry_run")
        self.assertEqual((store.saves, api.sent), ([], []))

    def test_requires_initialized_review_scope(self):
        self.assertEqual(
            tick(MemoryStore(review=False), FakeAPI(), config(ENABLED), now=MORNING)[
                "status"
            ],
            "not_initialized",
        )
        store = MemoryStore()
        store.root[STATE_KEY]["channel_id"] = "other"
        with self.assertRaises(ValueError):
            tick(store, FakeAPI(), config(ENABLED), now=MORNING)


class ReplyTests(unittest.TestCase):
    def setUp(self):
        self.store = MemoryStore()
        self.api = FakeAPI(self.store)
        tick(self.store, self.api, config(ENABLED), now=at(7, 35))
        self.prompt_id = self.store.root[KEY]["outbox"]["prompt:2026-11-27"][
            "message_id"
        ]

    def again(self, now=None):
        return tick(self.store, self.api, config(ENABLED), now=now or at(7, 50))

    def test_reply_records_entry_and_acks(self):
        self.api.athlete(
            2000, "185.4 this morning", parent=self.prompt_id, when=at(7, 45)
        )
        self.assertEqual(self.again()["recorded"], 1)
        entry = self.store.root[KEY]["entries"]["2026-11-27"]
        self.assertEqual(
            (entry["weight_lb"], entry["message_id"], entry["source"]),
            (185.4, "2000", "discord"),
        )
        ack = self.api.sent[-1]
        self.assertEqual((ack["reply_to"], ack["proactive"]), ("2000", False))
        self.assertIn("Logged 185.4 lb", ack["content"])

    def test_reply_with_a_naive_timestamp_is_rejected_not_misdated(self):
        # Discord always sends an offset; a naive one can't be placed on a local day.
        self.api.athlete(
            2000,
            "185.4",
            parent=self.prompt_id,
            when=datetime(2026, 11, 27, 7, 45),  # noqa: DTZ001 - naive on purpose: the test checks naive input
        )
        with self.assertRaisesRegex(ValueError, "aware_time_required"):
            self.again()

    def test_naive_time_in_stored_outbox_is_rejected(self):
        self.store.root[KEY]["outbox"]["prompt:2026-11-27"]["created_at"] = (
            "2026-11-27T07:35:00"
        )
        with self.assertRaisesRegex(ValueError, "aware_time_required"):
            self.again()

    def test_prompt_nonce_is_unchanged_by_the_shared_identity(self):
        # Same value the old bodyweight-local identity() produced, so messages
        # already queued keep their nonce and reconcile_event still finds them.
        nonce = self.store.root[KEY]["outbox"]["prompt:2026-11-27"]["nonce"]
        expected = hashlib.sha256(b"bodyweight:prompt:2026-11-27").hexdigest()[:24]
        self.assertEqual(nonce, expected)

    def test_unreadable_reply_to_prompt_asks_again(self):
        self.api.athlete(2000, "no scale here", parent=self.prompt_id, when=at(7, 45))
        self.again()
        self.assertEqual(self.store.root[KEY]["entries"], {})
        self.assertIn("couldn't read a weight", self.api.sent[-1]["content"])

    def test_other_users_and_workout_feedback_are_ignored(self):
        self.api.athlete(2000, "felt fine", parent="999", when=at(7, 45))  # check-in
        self.api.history.append(
            {
                "id": "2001",
                "author": {"id": "someone"},
                "content": "185",
                "timestamp": at(7, 46).isoformat(),
            }
        )
        self.api.athlete(2002, "Effort 7, knee fine", when=at(7, 47))
        self.api.athlete(2003, "effort 5/10 today", when=at(7, 48))
        self.api.athlete(2004, "pain 1 out of 10 this morning", when=at(7, 49))
        self.again()
        self.assertEqual(self.store.root[KEY]["entries"], {})
        self.assertEqual([e["kind"] for e in self.api.sent], ["prompt"])

    def test_weigh_in_in_own_words_is_recorded_wherever_posted(self):
        # plain, no prompt open (afternoon, the next day), or a Reply to a
        # workout check-in: a clear weigh-in is recorded either way.
        self.api.athlete(2000, "196.1lbs today!", when=at(15, 0, day=28))
        tick(self.store, self.api, config(ENABLED), now=at(15, 5, day=28))
        self.assertEqual(
            self.store.root[KEY]["entries"]["2026-11-28"]["weight_lb"], 196.1
        )
        self.api.athlete(
            2001,
            "Weighed in at 198.1lbs this morning",
            parent="999",
            when=at(9, 0, day=29),
        )
        tick(self.store, self.api, config(ENABLED), now=at(9, 5, day=29))
        entry = self.store.root[KEY]["entries"]["2026-11-29"]
        self.assertEqual((entry["weight_lb"], entry["message_id"]), (198.1, "2001"))
        acks = [e for e in self.api.sent if e["kind"] == "ack"]
        self.assertEqual([a["reply_to"] for a in acks], ["2000", "2001"])

    def test_this_morning_and_today_mean_the_local_day_of_the_message(self):
        # 20:00 Pacific on Nov 27 is already Nov 28 in UTC.
        self.api.athlete(2000, "194.3lbs this morning!", when=at(20, 0))
        self.again(at(20, 5))
        self.assertEqual(list(self.store.root[KEY]["entries"]), ["2026-11-27"])

    def test_mixed_message_asks_instead_of_recording(self):
        # the weight isn't guessed from a message about something else; the athlete
        # is asked to send the number alone. The workout part goes to the review
        # loop (tests/test_feedback_routing.py).
        self.api.athlete(2000, "196 and the run felt great", when=at(7, 45))
        self.again()
        self.assertEqual(self.store.root[KEY]["entries"], {})
        ask = self.api.sent[-1]
        self.assertEqual((ask["kind"], ask["reply_to"]), ("ack", "2000"))
        self.assertIn("Was 196 lb your weigh-in for Fri Nov 27?", ask["content"])
        self.assertIn("Send the number on its own (e.g. 196)", ask["content"])
        self.api.athlete(2001, "196", when=at(7, 55))
        self.again(at(8, 0))
        self.assertEqual(
            self.store.root[KEY]["entries"]["2026-11-27"]["message_id"], "2001"
        )
        self.assertIn("Logged 196 lb", self.api.sent[-1]["content"])

    def test_mixed_message_far_from_the_last_weight_asks_nothing(self):
        self.api.athlete(1999, "196", when=at(7, 45, day=26))
        self.api.athlete(2000, "Squats felt good. 225 today!", when=at(7, 45))
        self.api.athlete(2001, "Deadlift went well - 315!", when=at(7, 46))
        self.api.athlete(2002, "196 and the run felt great", when=at(7, 47))
        self.again()
        acks = [e for e in self.api.sent if e["kind"] == "ack"]
        self.assertEqual([a["reply_to"] for a in acks], ["1999", "2002"])
        self.assertIn("Was 196 lb your weigh-in", acks[-1]["content"])
        self.assertEqual(list(self.store.root[KEY]["entries"]), ["2026-11-26"])

    def test_mixed_message_with_an_already_logged_weight_asks_nothing(self):
        self.api.athlete(2000, "196 this morning", when=at(7, 45))
        self.api.athlete(2001, "196 and the run felt great", when=at(7, 46))
        self.again()
        acks = [e for e in self.api.sent if e["kind"] == "ack"]
        self.assertEqual([a["reply_to"] for a in acks], ["2000"])

    def test_same_weight_twice_in_a_day_gets_one_confirmation(self):
        # the audit saw "Logged 193.2 lb ... replaces the earlier 193.2 lb".
        self.api.athlete(2000, "193.2", when=at(7, 45))
        self.api.athlete(2001, "193.2 this morning", when=at(7, 46))
        self.again()
        self.api.athlete(2002, "193.2lbs today!", parent=self.prompt_id, when=at(8, 1))
        self.again(at(8, 5))
        acks = [e for e in self.api.sent if e["kind"] == "ack"]
        self.assertEqual(len(acks), 1)
        self.assertNotIn("replaces", acks[0]["content"])
        entry = self.store.root[KEY]["entries"]["2026-11-27"]
        self.assertEqual((entry["message_id"], entry.get("replaced")), ("2000", None))

    def test_same_weight_is_confirmed_again_if_the_first_ack_expired(self):
        self.api.athlete(2000, "193.2", when=at(7, 45))
        self.again()
        self.store.root[KEY]["outbox"]["ack:2000"]["status"] = "expired"
        self.api.athlete(2001, "193.2", when=at(8, 0))
        self.again(at(8, 5))
        self.assertEqual(self.store.root[KEY]["outbox"]["ack:2001"]["status"], "sent")

    def test_prompt_reply_with_other_words_points_the_rest_to_the_checkin(self):
        self.api.athlete(
            2000, "185 after coffee", parent=self.prompt_id, when=at(7, 45)
        )
        self.again()
        self.assertIn("send that part on its own", self.api.sent[-1]["content"])
        self.api.athlete(
            2001, "186 this morning", parent=self.prompt_id, when=at(7, 46)
        )
        self.again(at(7, 55))
        self.assertNotIn("on its own", self.api.sent[-1]["content"])

    def test_correction_replaces_same_day_and_keeps_history(self):
        self.api.athlete(2000, "158", when=at(7, 45))
        self.api.athlete(2001, "185", when=at(7, 46))
        self.again()
        entry = self.store.root[KEY]["entries"]["2026-11-27"]
        self.assertEqual(entry["weight_lb"], 185.0)
        self.assertEqual(entry["replaced"][0]["weight_lb"], 158.0)
        self.assertIn("replaces the earlier 158 lb", self.api.sent[-1]["content"])

    def test_outlier_ack_invites_correction(self):
        self.store.root[KEY]["entries"]["2026-11-26"] = {
            "weight_lb": 185.0,
            "weight_kg": 83.915,
            "message_id": "1",
        }
        self.api.athlete(2000, "195", when=at(7, 45))
        self.again()
        self.assertIn("+10.0 lb from Thu Nov 26", self.api.sent[-1]["content"])

    def test_cursor_prevents_reprocessing(self):
        self.api.athlete(2000, "185", when=at(7, 45))
        self.again()
        self.again(at(8, 5))
        self.assertEqual(len([e for e in self.api.sent if e["kind"] == "ack"]), 1)


class TrendTests(unittest.TestCase):
    today = date(2026, 11, 27)

    def series(self, start_lb, per_day, days, skip=()):
        return {
            self.today - timedelta(days=i): round(
                start_lb + per_day * (days - 1 - i), 2
            )
            for i in range(days)
            if i not in skip
        }

    def test_missing_days_are_unknown_not_zero(self):
        by_day = {
            self.today: 185.0,
            self.today - timedelta(days=1): 186.0,
            self.today - timedelta(days=2): 184.0,
        }
        avg = seven_day_average(by_day, self.today)
        self.assertIsNone(avg["average_lb"])  # 3 of 7 days is not enough
        self.assertEqual(avg["days_recorded"], 3)
        by_day[self.today - timedelta(days=5)] = 185.0
        self.assertEqual(seven_day_average(by_day, self.today)["average_lb"], 185.0)

    def test_weekly_change_still_compares_seven_day_averages(self):
        result = trend(self.series(184.0, 0.05, 14), self.today, 14)  # +0.35 lb/week
        self.assertAlmostEqual(result["weekly_change_lb"], 0.35, places=2)
        self.assertIsNotNone(result["current_seven_day_average"]["average_lb"])
        self.assertIsNotNone(result["prior_seven_day_average"]["average_lb"])

    def test_gaps_reduce_coverage_and_can_make_trend_unknown(self):
        result = trend(self.series(184.0, 0.05, 14, skip=(7, 8, 9, 10)), self.today, 14)
        self.assertIsNone(result["weekly_change_lb"])
        self.assertEqual(result["trend_vs_target"], "insufficient_data")
        self.assertEqual(len(result["missing_dates"]), 4)
        self.assertEqual(result["recorded_days"], 10)


class FittedTrendTests(unittest.TestCase):
    """the verdict comes from a 28-day fitted rate and its 95% range."""

    today = date(2026, 12, 27)
    # Morning-scale noise with a standard deviation near the athlete's ~1.5 lb (Dec 13 review).
    NOISE = [0.1, -0.4, 0.7, -1.1, 0.6, 0.0, -2.1, -0.0, 1.2, -2.5, 2.4, 1.8, 2.3, 1.6,
             -1.9, 0.5, 0.1, -1.0, 2.9, 1.2, 0.6, 1.1, 1.3, 0.8, -0.5, 1.6, 1.6, -0.6]  # fmt: skip

    def month(self, lb_per_week, keep=lambda i: i % 7 not in (2, 5)):
        """Four weeks of noisy weigh-ins, about 5 a week, ending today."""
        return {
            self.today - timedelta(days=27 - i): round(
                195.0 + lb_per_week / 7 * i + self.NOISE[i], 1
            )
            for i in range(28)
            if keep(i)
        }

    def test_noisy_flat_month_is_no_clear_miss(self):
        result = trend(self.month(0.0), self.today, 28)
        fit = result["fitted_rate"]
        self.assertEqual(fit["weigh_ins"], 20)
        self.assertTrue(fit["enough_data"])
        low, high = fit["range_95_lb_per_week"]
        self.assertLess(low, 0.25)
        self.assertGreater(high, 0.5)  # the range spans the target: no verdict
        self.assertEqual(result["trend_vs_target"], "no_clear_miss")
        self.assertIsNotNone(result["weekly_change_lb"])  # 7-day averages stay

    def test_clear_loss_is_below_target(self):
        result = trend(self.month(-1.0), self.today, 28)
        self.assertLess(result["fitted_rate"]["range_95_lb_per_week"][1], 0.25)
        self.assertEqual(result["trend_vs_target"], "below_target")

    def test_clear_fast_gain_is_above_target(self):
        result = trend(self.month(1.5), self.today, 28)
        self.assertGreater(result["fitted_rate"]["range_95_lb_per_week"][0], 0.5)
        self.assertEqual(result["trend_vs_target"], "above_target")

    def test_too_few_weigh_ins_is_insufficient_even_with_a_clear_rate(self):
        eleven = self.month(1.5, keep=lambda i: i % 7 in (0, 3, 6) and i > 0)
        self.assertEqual(len(eleven), 11)
        result = trend(eleven, self.today, 28)
        self.assertEqual(result["fitted_rate"]["weigh_ins"], 11)
        self.assertFalse(result["fitted_rate"]["enough_data"])
        self.assertIsNotNone(result["fitted_rate"]["lb_per_week"])  # shown, not judged
        self.assertEqual(result["trend_vs_target"], "insufficient_data")

    def test_weigh_ins_over_under_21_days_are_insufficient(self):
        last_20_days = self.month(1.5, keep=lambda i: i >= 8)  # 20 weigh-ins, 20 days
        result = trend(last_20_days, self.today, 28)
        self.assertEqual(result["fitted_rate"]["span_days"], 20)
        self.assertEqual(result["trend_vs_target"], "insufficient_data")
        last_21_days = self.month(1.5, keep=lambda i: i >= 7)
        self.assertEqual(
            trend(last_21_days, self.today, 28)["trend_vs_target"], "above_target"
        )

    def test_fit_ignores_weigh_ins_before_the_28_days(self):
        by_day = self.month(0.0)
        by_day[self.today - timedelta(days=40)] = 150.0  # far off, outside the window
        fit = trend(by_day, self.today, 28)["fitted_rate"]
        self.assertEqual(fit["weigh_ins"], 20)
        self.assertEqual(fit, trend(self.month(0.0), self.today, 28)["fitted_rate"])

    def test_two_week_rebound_after_a_dip_is_not_above_target(self):
        # Shaped like Dec 13: 12 weigh-ins over 16 days, a dip and a rebound. The old
        # week-against-week change read it as gaining too fast.
        weights = [195.8, 195.0, 194.6, 193.9, 193.5, 193.2, 194.0, 194.4, 195.1,
                   195.6, 195.9, 196.3]  # fmt: skip
        offsets = [15, 14, 12, 10, 9, 7, 5, 4, 3, 2, 1, 0]
        by_day = {
            self.today - timedelta(days=o): w
            for o, w in zip(offsets, weights, strict=True)
        }
        result = trend(by_day, self.today, 28)
        self.assertGreater(result["weekly_change_lb"], 0.5)
        self.assertEqual(result["trend_vs_target"], "insufficient_data")

    def test_classify_needs_the_whole_range_outside_the_target(self):
        def fit(low, high, enough=True):
            return {"enough_data": enough, "range_95_lb_per_week": [low, high]}

        self.assertEqual(classify(fit(0.51, 1.2), DEFAULT_TARGET), "above_target")
        self.assertEqual(classify(fit(0.5, 1.2), DEFAULT_TARGET), "no_clear_miss")
        self.assertEqual(classify(fit(-1.0, 0.24), DEFAULT_TARGET), "below_target")
        self.assertEqual(classify(fit(-1.0, 0.25), DEFAULT_TARGET), "no_clear_miss")
        self.assertEqual(classify(fit(0.3, 0.4), DEFAULT_TARGET), "no_clear_miss")
        self.assertEqual(
            classify(fit(2.0, 3.0, False), DEFAULT_TARGET), "insufficient_data"
        )
        self.assertEqual(
            classify(
                {"enough_data": True, "range_95_lb_per_week": None}, DEFAULT_TARGET
            ),
            "insufficient_data",
        )

    def test_smoothed_trend_skips_missing_days(self):
        d = self.today
        smooth = smoothed_trend({d - timedelta(days=3): 190.0, d: 200.0})
        self.assertEqual(set(smooth), {d - timedelta(days=3), d})  # no filled-in days
        self.assertEqual(smooth[d - timedelta(days=3)], 190.0)
        # A 3-day gap moves the trend 1 - 0.9**3 = 27.1% of the way.
        self.assertAlmostEqual(smooth[d], 192.71, places=2)
        result = trend({d - timedelta(days=3): 190.0, d: 200.0}, d, 4)
        self.assertEqual(
            [r["trend_weight_lb"] for r in result["daily"]], [190.0, None, None, 192.71]
        )
        self.assertEqual(result["trend_weight"]["weight_lb"], 192.71)
        self.assertEqual(result["trend_weight"]["as_of"], str(d))

    def test_t95_matches_tables(self):
        self.assertEqual(t95(1), 12.706)
        self.assertEqual(t95(10), 2.228)
        self.assertAlmostEqual(t95(60), 2.000, places=2)
        self.assertAlmostEqual(t95(120), 1.980, places=2)


class QueryTests(unittest.TestCase):
    NOW = datetime(2026, 11, 27, 20, tzinfo=UTC)  # Nov 27 Pacific

    def test_weight_query_merges_sources_read_only_with_receipt(self):
        entries = {
            str(date(2026, 11, 27) - timedelta(days=i)): {
                "weight_kg": round((185.0 + 0.05 * (13 - i)) / bodyweight.LB_PER_KG, 3),
                "message_id": f"m{i}",
                "recorded_at": "2026-11-27T15:40:00+00:00",
                "value_entered": 185,
                "unit_entered": "lb",
            }
            for i in range(14)
            if i != 3
        }
        healthkit = [
            {
                "date": date(2026, 11, 24),
                "weight_kg": Decimal("84.10"),
            },  # fills Discord gap
            {"date": date(2026, 11, 27), "weight_kg": Decimal("90.00")},
        ]  # Discord wins
        db = FakeDB(
            [
                None,
                {"home_tz": ZONE},
                {"value": {"entries": entries}},
                {"value": {}},
                healthkit,
                [],
            ]
        )
        result = TrainerQueries(db, "alex").query("weight", now=self.NOW, days=7)
        self.assertTrue(
            db.c.calls[0][0].startswith(
                "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"
            )
        )
        self.assertTrue(
            all(
                not sql.lstrip().upper().startswith(("UPDATE", "INSERT", "DELETE"))
                for sql, _ in db.c.calls
            )
        )
        data = result["data"]
        self.assertEqual([e["date"] for e in data["entries"]][0], "2026-11-21")
        by_date = {e["date"]: e for e in data["entries"]}
        self.assertEqual(by_date["2026-11-24"]["source"], "apple_health")
        self.assertEqual(by_date["2026-11-27"]["source"], "discord")
        self.assertEqual(
            by_date["2026-11-27"]["also_recorded"]["source"], "apple_health"
        )
        # 14 weigh-ins over 14 days: too short, and too short, for a verdict.
        self.assertEqual(data["trend_vs_target"], "insufficient_data")
        self.assertEqual(
            data["fitted_rate"]["weigh_ins"], 14
        )  # HealthKit fills the gap
        self.assertEqual(data["calculation_version"], 2)
        # --days 7 still reads the whole 28-day fit window and the smoothing look-back.
        weight_sql = [args for sql, args in db.c.calls if "weight_kg" in sql][0]
        self.assertEqual(weight_sql[1], date(2026, 11, 27) - timedelta(days=48))
        self.assertEqual(result["window"]["fit_window_start"], "2026-10-31")
        self.assertIn("weight:discord:m0", result["receipt"]["record_refs"])
        self.assertIn("metric:weight:2026-11-24", result["receipt"]["record_refs"])
        self.assertEqual(result["window"]["end_inclusive"], "2026-11-27")
        self.assertEqual(
            data["target_lb_per_week"],
            {"min_lb_per_week": 0.25, "max_lb_per_week": 0.5},
        )

    def test_empty_store_reports_unknown(self):
        db = FakeDB([None, {"home_tz": ZONE}, {"value": None}, {"value": None}, [], []])
        data = TrainerQueries(db, "alex").query("weight", now=self.NOW, days=7)["data"]
        self.assertEqual(
            (data["recorded_days"], data["trend_vs_target"]), (0, "insufficient_data")
        )
        self.assertEqual(len(data["missing_dates"]), 7)
        self.assertFalse(data["prompt_configured"])

    def test_saved_goal_target_overrides_default(self):
        db = FakeDB(
            [
                None,
                {"home_tz": ZONE},
                {"value": None},
                {
                    "value": {
                        "bodyweight_trend": {
                            "min_lb_per_week": 0.1,
                            "max_lb_per_week": 0.3,
                        }
                    }
                },
                [],
                [],
            ]
        )
        result = TrainerQueries(db, "alex").query("weight", now=self.NOW, days=7)
        self.assertEqual(result["data"]["target_source"], "goal:bodyweight_trend")
        self.assertIn("goal:bodyweight_trend", result["receipt"]["record_refs"])


class HealthKitTests(unittest.TestCase):
    def test_healthkit_body_mass_validation(self):
        self.assertEqual(bodyweight.healthkit_kg("84.1"), 84.1)
        for value in (None, "", "nan", "5", "400"):
            self.assertIsNone(bodyweight.healthkit_kg(value))

    def test_optional_export_column_fills_daily_metrics_weight(self):
        import tempfile
        from pathlib import Path
        from trainer.sync_service import SyncService

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "daily_metrics.csv"
            path.write_text(
                "date,step_count,body_mass_kg\n2026-11-26,9000,84.1\n2026-11-27,100,\n"
            )
            rows = {
                r["date"]: r for r in SyncService._parse_daily_metrics_csv(path, {})
            }
        self.assertEqual(rows["2026-11-26"]["weight_kg"], 84.1)
        self.assertIsNone(
            rows["2026-11-27"]["weight_kg"]
        )  # COALESCE upsert keeps any stored value


if __name__ == "__main__":
    unittest.main()
