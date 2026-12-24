import copy
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4
from zoneinfo import ZoneInfo
from trainer.sync_alerts import (
    KEY,
    AlertAPI,
    AlertStore,
    alert_text,
    new_state,
    observe,
    evaluate,
    deliver,
    tick,
    set_offline,
    healthkit_waking_hours,
    waking_hours,
)

URL = os.environ.get("STATE_STORE_TEST_DATABASE_URL")
SCHEMA = (
    Path(__file__).resolve().parents[1]
    / "src/trainer/migrations/001_initial_schema.sql"
)
NOW = datetime(2026, 11, 3, 18, tzinfo=timezone.utc)  # 10am Pacific


def data(
    apple_age=0,
    hevy_age=0,
    failures=0,
    failure_kind=None,
    server_failures=0,
    server_minutes=60,
    schema_mismatch=False,
):
    return dict(
        healthkit=dict(
            last_success=(NOW - timedelta(hours=apple_age)).isoformat(),
            failure_kind=failure_kind,
            server_failures=server_failures,
            server_failure_minutes=server_minutes,
            schema_mismatch=schema_mismatch,
        ),
        hevy=dict(
            last_success=(NOW - timedelta(hours=hevy_age)).isoformat(),
            failures=failures,
        ),
    )


def initial():
    return new_state(NOW - timedelta(days=7), "channel", "user")


def step(state, now=NOW, rows=None):
    return evaluate(state, observe(rows or data(apple_age=60), state, now), now)


class API:
    def __init__(self):
        self.sent = []
        self.edits = []
        self.history = []
        self.fail = None
        self.saves = []

    def cursor(self):
        return "0"

    def send(self, incident, content):
        assert (
            self.saves[-1]["incidents"][incident["source"]]["delivery"] == "attempted"
        )
        if self.fail == "before":
            raise TimeoutError()
        if self.fail == "rate":
            raise RuntimeError("discord_http_429")
        m = dict(id=str(len(self.sent) + 1), incident=incident["id"])
        self.sent.append(content)
        self.history.append(m)
        if self.fail == "after":
            raise TimeoutError()
        return m

    def find(self, incident):
        return next((m for m in self.history if m["incident"] == incident["id"]), None)

    def update(self, incident, recovered=True):
        self.edits.append((incident["id"], recovered))

    def save(self, state):
        self.saves.append(copy.deepcopy(state))


def send(state, api, now=NOW, zone="America/Los_Angeles"):
    return deliver(state, api, api.save, now, zone)


class AlertTests(unittest.TestCase):
    def test_normal_delays_and_zero_workouts_do_not_alert(self):
        s = initial()
        for rows in (data(17, 23), data(0, 0, failures=8), data(0, 100, failures=0)):
            updated = step(s, rows=rows)
            self.assertEqual(updated["incidents"], {})
        self.assertEqual(observe(data(0, 100, 0), s, NOW)["hevy"]["health"], "unknown")

    def test_suspect_then_confirm_fifteen_minutes_later_and_send_once(self):
        # Last export 16:00 Monday: 6 waking hours that day, 2 by 10:00 Tuesday.
        rows = data(apple_age=18)
        s = step(initial(), rows=rows)
        api = API()
        self.assertFalse(s["incidents"]["healthkit"]["confirmed"])
        self.assertEqual(send(s, api)["sent"], 0)
        s = step(s, NOW + timedelta(minutes=5), rows)
        self.assertEqual(send(s, api, NOW + timedelta(minutes=5))["sent"], 0)
        s = step(s, NOW + timedelta(minutes=15), rows)
        self.assertEqual(send(s, api, NOW + timedelta(minutes=15))["sent"], 1)
        for h in (1, 7, 24, 48):
            s = step(s, NOW + timedelta(hours=h), rows)
            send(s, api, NOW + timedelta(hours=h))
        self.assertEqual(len(api.sent), 1)

    def test_waking_hours_skip_nights_and_follow_zone_and_dst(self):
        pacific = "America/Los_Angeles"

        def at(month, day, hour=0):
            local = datetime(2026, month, day, hour, tzinfo=ZoneInfo(pacific))
            return local.astimezone(timezone.utc)

        for start, end, expected in (
            (at(11, 3, 10), at(11, 3, 18), 8),
            (at(11, 3, 21), at(11, 4, 15), 8),
            (at(11, 3, 22), at(11, 4, 8), 0),
            (at(11, 3, 1), at(11, 3, 7), 0),
            (at(11, 3), at(11, 6), 42),
            # The clocks change overnight on Nov 1 and Mar 8; waking hours don't.
            (at(10, 31), at(11, 2), 28),
            (at(3, 7), at(3, 9), 28),
        ):
            with self.subTest(start=start, end=end):
                self.assertEqual(waking_hours(start, end, pacific), expected)
        # 10:00-18:00 Pacific is 07:00-15:00 the next morning in Auckland.
        self.assertEqual(
            waking_hours(at(11, 3, 10), at(11, 3, 18), "Pacific/Auckland"), 7
        )
        self.assertEqual(waking_hours(at(11, 3), at(11, 4), pacific, 20, 9), 11)

    def test_normal_overnight_gap_is_healthy_where_a_daytime_gap_is_not(self):
        s = initial()
        morning = NOW - timedelta(hours=2)  # 08:00
        overnight = dict(
            data(), healthkit=dict(last_success=data(14)["healthkit"]["last_success"])
        )
        self.assertEqual(
            observe(overnight, s, morning)["healthkit"]["health"], "healthy"
        )
        evening = NOW + timedelta(hours=8)  # 18:00, export from 10:00
        self.assertEqual(observe(data(), s, evening)["healthkit"]["health"], "stale")

    def test_healthkit_limit_can_be_configured(self):
        for value, expected in (("12", 12), ("0", 8), (None, 8)):
            env = {"TRAINER_ATHLETE_ID": "alex"}
            if value:
                env["HEALTHKIT_STALE_WAKING_HOURS"] = value
            with patch.dict("os.environ", env, clear=True):
                self.assertEqual(healthkit_waking_hours(), expected)
        rows = data(apple_age=18)
        found = observe(rows, initial(), NOW, healthkit_limit=9)
        self.assertEqual(found["healthkit"]["health"], "healthy")

    def test_tick_uses_saved_quiet_hours_and_zone(self):
        root = {
            KEY: initial(),
            "post_workout_review_v1": {"quiet_start": 20, "quiet_end": 9},
        }
        store = Mock(root=lambda: root, evidence=lambda: data(apple_age=18))
        api = Mock(channel="channel", user="user")
        # 16:00-20:00 and 09:00-10:00 is 5 waking hours, not the default 8.
        result = tick(store, api, NOW, dry_run=True)
        self.assertEqual(result["observations"]["healthkit"]["health"], "healthy")
        root["post_workout_review_v1"] = {}
        result = tick(store, api, NOW, dry_run=True)
        self.assertEqual(result["observations"]["healthkit"]["health"], "stale")

    def test_phone_that_uploads_once_and_goes_silent_again_pings_again(self):
        api = API()
        s, last = initial(), NOW - timedelta(hours=18)
        single = NOW + timedelta(hours=9)  # one manual upload at 19:00, then nothing
        sent_at = []
        t = NOW
        while t < NOW + timedelta(days=9):
            if t >= single:
                last = single
            rows = dict(
                healthkit={"last_success": last.isoformat()},
                hevy={"last_success": t.isoformat(), "failures": 0},
            )
            s = step(s, t, rows)
            if send(s, api, t)["sent"]:
                sent_at.append(t)
            t += timedelta(minutes=15)
        self.assertEqual(
            sent_at,
            # 10:15 that day, then 13:15 the next: 3 + 5 waking hours after 19:00.
            [NOW + timedelta(minutes=15), NOW + timedelta(hours=27, minutes=15)],
        )
        self.assertEqual([e[1] for e in api.edits], [True])

    def test_returning_server_fault_edits_the_message_without_a_new_ping(self):
        failing = dict(server_failures=2, schema_mismatch=True)
        api, s, t = API(), initial(), NOW
        for minutes, rows in (
            (0, data(1, **failing)),
            (15, data(1, **failing)),
            (30, data(0)),
            (60, data(-0.5, **failing)),
            (75, data(-0.5, **failing)),
        ):
            t = NOW + timedelta(minutes=minutes)
            s = step(s, t, rows)
            send(s, api, t)
        self.assertEqual(len(api.sent), 1)
        self.assertEqual([e[1] for e in api.edits], [True, False])

    def test_snooze_restarts_the_count_but_never_resolves_a_sent_alert(self):
        rows = data(apple_age=18)
        until = (NOW + timedelta(hours=1)).isoformat()
        later = NOW + timedelta(hours=2)
        # Unsent: the hour since the snooze ended is all that counts.
        s = step(set_offline(initial(), until, NOW), later, rows)
        self.assertEqual(s["incidents"], {})
        s = step(s, NOW + timedelta(hours=9), rows)
        self.assertIn("healthkit", s["incidents"])
        # Sent: only a newer export may edit the message to "Resolved".
        api = API()
        s = step(step(initial(), rows=rows), NOW + timedelta(minutes=15), rows)
        self.assertEqual(send(s, api, NOW + timedelta(minutes=15))["sent"], 1)
        s = step(set_offline(s, until, NOW + timedelta(minutes=20)), later, rows)
        self.assertEqual(send(s, api, later)["recovery_edits"], 0)
        s = step(s, later, data())
        self.assertEqual(send(s, api, later)["recovery_edits"], 1)

    def test_recovery_before_confirmation_cancels_suspicion(self):
        s = step(initial())
        s = step(s, NOW + timedelta(hours=6), data())
        self.assertNotIn("healthkit", s["incidents"])
        self.assertEqual(send(s, API(), NOW + timedelta(hours=6))["sent"], 0)

    def test_quiet_queue_is_rechecked_and_cancelled_when_fresh(self):
        s = step(initial())
        t = NOW + timedelta(hours=12)  # 10pm Pacific
        s = step(s, t)
        api = API()
        self.assertEqual(send(s, api, t)["sent"], 0)
        t += timedelta(hours=10)
        fresh = dict(
            healthkit={"last_success": t.isoformat()},
            hevy={"last_success": t.isoformat(), "failures": 0},
        )
        s = step(s, t, fresh)
        self.assertEqual(send(s, api, t)["sent"], 0)
        self.assertEqual(api.sent, [])

    def test_timezone_not_runner_clock_controls_quiet_hours(self):
        s = step(step(initial()), NOW + timedelta(hours=6))
        api = API()
        # midnight UTC is 1pm New Zealand, while another zone is asleep.
        self.assertEqual(
            send(s, api, NOW + timedelta(hours=6), "Pacific/Auckland")["sent"], 1
        )

    def test_offline_interval_does_not_count_toward_confirmation(self):
        s = step(initial())
        s["offline_until"] = (NOW + timedelta(hours=24)).isoformat()
        s = step(s, NOW + timedelta(hours=12))
        self.assertEqual(s["incidents"], {})
        s = step(s, NOW + timedelta(hours=25))
        self.assertEqual(s["incidents"], {})
        t = NOW + timedelta(hours=32)  # 8 waking hours after the snooze ended
        s = step(s, t)
        self.assertFalse(s["incidents"]["healthkit"]["confirmed"])
        self.assertEqual(send(s, API(), t)["sent"], 0)

    def test_offline_configuration_clears_suspicion_even_without_a_worker_tick(self):
        s = step(initial())
        s = set_offline(s, NOW + timedelta(hours=24), NOW)
        t = NOW + timedelta(hours=32)
        s = step(s, t)
        self.assertFalse(s["incidents"]["healthkit"]["confirmed"])
        s["incidents"]["healthkit"]["delivery"] = "uncertain"
        s = set_offline(s, t + timedelta(hours=24), t)
        self.assertEqual(s["incidents"]["healthkit"]["delivery"], "uncertain")
        with self.assertRaises(ValueError):
            set_offline(s, NOW, t)

    def test_offline_until_without_a_time_zone_is_rejected(self):
        # A naive --until would be compared against an aware "now"; refuse it.
        s = initial()
        for until in ("2026-11-04T18:00:00", datetime(2026, 11, 4, 18)):  # noqa: DTZ001 - naive on purpose: the test checks naive input
            with self.assertRaisesRegex(ValueError, "aware_time_required"):
                set_offline(s, until, NOW)

    def test_naive_time_in_stored_state_is_rejected_not_misread(self):
        s = initial()
        s["offline_until"] = "2026-11-04T18:00:00"
        with self.assertRaisesRegex(ValueError, "aware_time_required"):
            step(s, NOW)

    def test_recovery_edit_no_ping_and_flapping_reuses_same_incident(self):
        t = NOW + timedelta(hours=6)
        s = step(step(initial()), t)
        api = API()
        send(s, api, t)
        iid = s["incidents"]["healthkit"]["id"]
        t += timedelta(hours=1)
        s = step(s, t, data())
        send(s, api, t)
        self.assertEqual(api.edits, [(iid, True)])
        t += timedelta(hours=1)
        s = step(s, t)
        send(s, api, t)
        self.assertEqual(api.edits[-1], (iid, False))
        self.assertEqual(len(api.sent), 1)
        t += timedelta(hours=1)
        s = step(s, t, dict(data(), healthkit={"last_success": t.isoformat()}))
        send(s, api, t)
        self.assertEqual(api.edits[-1], (iid, True))
        t += timedelta(hours=24)
        # Use an actual fresh export at that later observation (not future evidence).
        fresh = dict(
            healthkit={"last_success": t.isoformat()},
            hevy={"last_success": t.isoformat(), "failures": 0},
        )
        s = step(s, t, fresh)
        self.assertNotIn("healthkit", s["incidents"])
        later = t + timedelta(hours=54)
        s = step(s, later, fresh)
        self.assertNotEqual(s["incidents"]["healthkit"]["id"], iid)

    def test_accept_then_timeout_recovers_without_second_post(self):
        t = NOW + timedelta(hours=6)
        s = step(step(initial()), t)
        api = API()
        api.fail = "after"
        self.assertEqual(send(s, api, t)["uncertain"], 1)
        api.fail = None
        send(s, api, t)
        self.assertEqual(len(api.sent), 1)
        self.assertEqual(s["incidents"]["healthkit"]["delivery"], "sent")

    def test_absent_history_after_ambiguous_send_never_blindly_retries(self):
        t = NOW + timedelta(hours=6)
        s = step(step(initial()), t)
        api = API()
        api.fail = "before"
        send(s, api, t)
        api.fail = None
        for _ in range(3):
            self.assertEqual(send(s, api, t)["uncertain"], 1)
        self.assertEqual(api.sent, [])

    def test_recovered_ambiguous_post_still_reconciles_and_edits(self):
        t = NOW + timedelta(hours=6)
        s = step(step(initial()), t)
        api = API()
        api.fail = "after"
        send(s, api, t)
        t += timedelta(hours=1)
        s = step(s, t, data())
        api.fail = None
        send(s, api, t)
        self.assertEqual(len(api.sent), 1)
        self.assertEqual(len(api.edits), 1)

    def test_only_definite_rate_limit_retries(self):
        t = NOW + timedelta(hours=6)
        s = step(step(initial()), t)
        api = API()
        api.fail = "rate"
        send(s, api, t)
        self.assertEqual(s["incidents"]["healthkit"]["delivery"], "pending")
        api.fail = None
        self.assertEqual(send(s, api, t)["sent"], 1)

    def test_repeated_healthkit_server_failures_escalate_in_15_minutes(self):
        # A single transient server error does not alert when data is fresh.
        s = step(initial(), rows=data(apple_age=1, server_failures=1))
        self.assertEqual(s["incidents"], {})

        # One upload's quick retries aren't an outage, unless the schema is wrong.
        burst = data(apple_age=1, server_failures=3, server_minutes=0.1)
        self.assertEqual(step(initial(), rows=burst)["incidents"], {})
        burst["healthkit"]["schema_mismatch"] = True
        self.assertIn("healthkit", step(initial(), rows=burst)["incidents"])

        # Two or more server-side failures start an import_failure suspicion right away.
        rows = data(apple_age=1, failure_kind="import_failure", server_failures=2)
        s = step(initial(), rows=rows)
        self.assertIn("healthkit", s["incidents"])
        self.assertEqual(s["incidents"]["healthkit"]["cause"], "import_failure")
        self.assertFalse(s["incidents"]["healthkit"]["confirmed"])

        api = API()
        self.assertEqual(send(s, api)["sent"], 0)

        # Confirmed by the next 15-minute check, even one that starts a little early.
        t = NOW + timedelta(minutes=14, seconds=50)
        s = step(s, t, rows)
        self.assertTrue(s["incidents"]["healthkit"]["confirmed"])
        self.assertEqual(send(s, api, t)["sent"], 1)
        self.assertIn("no phone troubleshooting", api.sent[0])

    def test_healthkit_server_failure_suspicion_cancels_on_recovery_and_respects_quiet_hours(
        self,
    ):
        rows = data(apple_age=1, server_failures=2)
        s = step(initial(), rows=rows)
        # Fresh upload before the 15-minute confirmation cancels cleanly.
        s = step(s, NOW + timedelta(minutes=10), data(apple_age=0, server_failures=0))
        self.assertEqual(s["incidents"], {})

        # Quiet hours still hold a confirmed server-failure alert until morning.
        night = NOW + timedelta(hours=12)  # 10pm Pacific
        s = step(initial(), night, rows)
        s = step(s, night + timedelta(minutes=15), rows)
        self.assertTrue(s["incidents"]["healthkit"]["confirmed"])
        api = API()
        self.assertEqual(send(s, api, night + timedelta(minutes=15))["sent"], 0)
        self.assertEqual(api.sent, [])

    def test_alert_store_evidence_counts_schema_mismatch_server_failures(self):
        cur = Mock()
        cur.fetchone.side_effect = [
            {"last_success": NOW, "last_import": NOW + timedelta(minutes=2)},
            {"failure_kind": "import_failure"},
            {"server_failures": 3},
            {"last_success": NOW},
            {"failures": 0},
        ]
        db = Mock()
        db.get_cursor.return_value.__enter__ = Mock(return_value=cur)
        db.get_cursor.return_value.__exit__ = Mock(return_value=False)

        evidence = AlertStore(db, athlete="alex").evidence()
        self.assertEqual(evidence["healthkit"]["failure_kind"], "import_failure")
        self.assertEqual(evidence["healthkit"]["server_failures"], 3)
        sql_calls = " ".join(c.args[0] for c in cur.execute.call_args_list)
        self.assertIn("schema_mismatch", sql_calls)
        # Failures count from when the import landed, not when the export was made.
        for call in cur.execute.call_args_list[1:3]:
            self.assertEqual(call.args[1][1], NOW + timedelta(minutes=2))

    def test_hevy_requires_stale_success_and_multiple_failures(self):
        s = initial()
        self.assertEqual(step(s, rows=data(0, 25, 1))["incidents"], {})
        s = step(s, rows=data(0, 25, 2))
        self.assertIn("hevy", s["incidents"])
        # Hevy still requires the 6-hour confirmation window.
        s = step(s, NOW + timedelta(hours=2), rows=data(0, 27, 2))
        self.assertFalse(s["incidents"]["hevy"]["confirmed"])
        s = step(s, NOW + timedelta(hours=6), rows=data(0, 31, 2))
        self.assertTrue(s["incidents"]["hevy"]["confirmed"])
        self.assertEqual(step(initial(), rows=data(0, 23, 2))["incidents"], {})

    def test_unknown_evidence_cannot_confirm_or_deliver_old_suspicion(self):
        s = step(initial(), rows=data(0, 25, 2))
        t = NOW + timedelta(hours=6)
        s = step(s, t, data(0, 25, 0))
        self.assertEqual(send(s, API(), t)["sent"], 0)
        s = step(s, t, data(0, 25, 2))
        self.assertFalse(s["incidents"]["hevy"]["confirmed"])

    def test_failure_messages_distinguish_server_and_phone(self):
        for cause, expected in [
            ("import_failure", "no phone troubleshooting"),
            ("upload_missing", "tap"),
            ("upload_rejected", "rejected"),
        ]:
            s = step(initial(), rows=data(60, 0, 0, cause))
            t = NOW + timedelta(hours=6)
            s = step(s, t, data(60, 0, 0, cause))
            api = API()
            send(s, api, t)
            self.assertIn(expected, api.sent[0])

    def test_server_side_messages_point_to_the_coaching_session(self):
        last = NOW.isoformat()
        for incident, expected in [
            (
                dict(source="hevy", last_success=last),
                "ask the coaching session to inspect the Hevy connection",
            ),
            (
                dict(source="healthkit", cause="import_failure", last_success=last),
                "Ask the coaching session to inspect the trainer import service",
            ),
            (
                dict(source="healthkit", cause="upload_rejected", last_success=last),
                "share any error with the coaching session if it persists",
            ),
        ]:
            text = alert_text(incident, "America/Los_Angeles")
            self.assertIn(expected, text)
            self.assertNotIn("Codex", text)

    def test_disabled_and_dry_run_do_not_touch_discord_or_persist(self):
        store = Mock()
        api = Mock()
        store.root.return_value = {}
        self.assertEqual(tick(store, api, NOW)["status"], "disabled")
        api.check.assert_not_called()
        api.channel = "channel"
        api.user = "user"
        store.root.return_value = {KEY: initial()}
        store.evidence.return_value = data(60)
        r = tick(store, api, NOW, dry_run=True)
        self.assertEqual(r["status"], "dry_run")
        store.save.assert_not_called()
        api.check.assert_not_called()
        api.request.assert_not_called()

    def test_healthy_tick_writes_only_monitor_state_and_never_calls_discord(self):
        store = Mock()
        api = Mock(channel="channel", user="user")
        root = {KEY: initial(), "unrelated": {"keep": True}}
        store.root.return_value = copy.deepcopy(root)
        store.evidence.return_value = data()
        result = tick(store, api, NOW)
        self.assertEqual(result["sent"], 0)
        store.save.assert_called_once()
        self.assertNotIn("unrelated", store.save.call_args.args[0])
        api.check.assert_not_called()
        api.request.assert_not_called()
        self.assertEqual(root["unrelated"], {"keep": True})

    def test_scope_mismatch_refuses_delivery(self):
        store = Mock()
        store.root.return_value = {KEY: initial()}
        api = Mock()
        api.channel = "wrong"
        api.user = "user"
        with self.assertRaises(ValueError):
            tick(store, api, NOW)
        store.evidence.assert_not_called()

    def test_unknown_after_ambiguous_send_does_not_claim_recovery(self):
        t = NOW + timedelta(hours=6)
        s = step(step(initial()), t)
        api = API()
        api.fail = "after"
        send(s, api, t)
        rows = data()
        rows["healthkit"]["last_success"] = (t + timedelta(days=1)).isoformat()
        s = step(s, t, rows)
        api.fail = None
        send(s, api, t)
        self.assertEqual(api.edits, [])
        self.assertEqual(s["incidents"]["healthkit"]["delivery"], "sent")

    def test_bot_history_reconciliation_does_not_trust_user_markers(self):
        api = Mock()
        api.bot_id = "bot"
        incident = dict(id="incident", history_after="0")
        rows = [
            dict(
                id="1",
                author={"id": "user"},
                embeds=[{"footer": {"text": "PT sync alert incident"}}],
            ),
            dict(
                id="2",
                author={"id": "bot"},
                embeds=[{"footer": {"text": "PT sync alert other"}}],
            ),
        ]
        api.messages.return_value = rows
        self.assertIsNone(AlertAPI(api).find(incident))
        rows.append(
            dict(
                id="3",
                author={"id": "bot"},
                embeds=[{"footer": {"text": "PT sync alert incident"}}],
            )
        )
        self.assertEqual(AlertAPI(api).find(incident)["id"], "3")

    def test_payloads_only_mention_owner_once_and_recovery_has_no_mentions(self):
        api = Mock(channel="channel", user="user")
        client = AlertAPI(api)
        i = dict(id="id", source="healthkit", message_id="1")
        client.send(i, "missing")
        payload = api.request.call_args.kwargs["json"]
        self.assertEqual(payload["allowed_mentions"]["users"], ["user"])
        self.assertTrue(payload["enforce_nonce"])
        client.update(i)
        payload = api.request.call_args.kwargs["json"]
        self.assertEqual(payload["allowed_mentions"]["users"], [])
        self.assertNotIn("<@", payload["content"])


class WorkerIntegrationTests(unittest.TestCase):
    def run_worker(self, review_error=False, alert_error=False, dry_run=False):
        from unittest.mock import patch
        from trainer.commands import run_workout_reviews as worker

        env = dict(
            DATABASE_URL="postgresql://example.invalid/test",
            DISCORD_BOT_TOKEN="test",
            DISCORD_CHANNEL_ID="channel",
            DISCORD_ATHLETE_USER_ID="user",
            TRAINER_ATHLETE_ID="alex",
        )
        db = Mock()
        db.get_cursor.return_value.__enter__ = Mock(return_value=Mock())
        db.get_cursor.return_value.__exit__ = Mock(return_value=False)
        db.get_cursor.return_value.__enter__.return_value.fetchone.return_value = {
            "acquired": True
        }
        with (
            patch.dict("os.environ", env, clear=True),
            patch("sys.argv", ["worker"] + (["--dry-run"] if dry_run else [])),
            patch.object(worker, "Database", return_value=db),
            patch("trainer.migrate.check"),
            patch.object(worker, "DiscordAPI"),
            patch.object(
                worker,
                "tick",
                side_effect=RuntimeError() if review_error else None,
                return_value={"status": "completed"},
            ) as review,
            patch(
                "trainer.sync_alerts.tick",
                side_effect=RuntimeError() if alert_error else None,
                return_value={"status": "completed"},
            ) as alerts,
            patch("builtins.print"),
        ):
            code = worker.main()
            review.assert_called_once()
            alerts.assert_called_once()
            self.assertEqual(alerts.call_args.kwargs["dry_run"], dry_run)
            return code

    def test_alert_pass_runs_when_review_fails(self):
        self.assertEqual(self.run_worker(review_error=True), 1)

    def test_alert_failure_does_not_prevent_review(self):
        self.assertEqual(self.run_worker(alert_error=True), 1)

    def test_cloud_dry_run_propagates_to_both_passes(self):
        self.assertEqual(self.run_worker(dry_run=True), 0)


@unittest.skipUnless(URL, "requires STATE_STORE_TEST_DATABASE_URL (throwaway Postgres)")
class EvidenceTests(unittest.TestCase):
    """The evidence SQL against the real schema."""

    def setUp(self):
        import psycopg2
        from psycopg2.extensions import make_dsn
        from trainer.db import Database

        schema = "sync_alerts_test_" + uuid4().hex[:12]
        admin = psycopg2.connect(URL)
        admin.autocommit = True
        self.cursor = admin.cursor()
        self.cursor.execute(f"CREATE SCHEMA {schema}")
        self.cursor.execute(f"SET search_path={schema}")
        self.cursor.execute(SCHEMA.read_text())
        self.cursor.execute("INSERT INTO athlete (athlete_id,name) VALUES ('alex','A')")
        db = Database(make_dsn(URL, options=f"-csearch_path={schema}"))
        self.store = AlertStore(db, athlete="alex")
        self.addCleanup(admin.close)
        self.addCleanup(self.cursor.execute, f"DROP SCHEMA {schema} CASCADE")
        self.addCleanup(db.close)

    def upload(self, generated, completed):
        self.cursor.execute(
            """INSERT INTO health_upload_receipt
               (athlete_id,batch_id,payload_sha256,generated_at,completed_at,result)
               VALUES ('alex',%s,'x',%s,%s,'{"status":"completed"}')""",
            (str(uuid4()), generated, completed),
        )

    def failed_upload(self, at, error):
        self.cursor.execute(
            """INSERT INTO sync_run
               (athlete_id,source,trigger_type,status,error_message,started_at,finished_at)
               VALUES ('alex','apple_health','direct_upload','failed',%s,%s,%s)""",
            (error, at, at),
        )

    def health(self):
        found = observe(self.store.evidence(), initial(), NOW)["healthkit"]
        return found["health"], found["cause"]

    def test_no_uploads_or_failures(self):
        self.assertEqual(self.store.evidence()["healthkit"]["server_failures"], 0)

    def test_failures_before_a_successful_retry_do_not_count(self):
        made = NOW - timedelta(minutes=30)
        self.failed_upload(made + timedelta(seconds=5), "import_failed")
        self.failed_upload(made + timedelta(minutes=8), "import_failed")
        self.upload(made, made + timedelta(minutes=10))
        self.assertEqual(self.health(), ("healthy", "upload_missing"))

    def test_one_upload_retrying_is_not_an_outage_but_a_second_upload_is(self):
        self.upload(NOW - timedelta(hours=2), NOW - timedelta(hours=2))
        first = NOW - timedelta(hours=1)
        for seconds in (0, 2, 6):
            self.failed_upload(
                first + timedelta(seconds=seconds), "service_unavailable"
            )
        self.assertEqual(self.health()[0], "healthy")
        self.failed_upload(NOW - timedelta(minutes=5), "service_unavailable")
        self.assertEqual(self.health(), ("stale", "import_failure"))

    def test_a_schema_mismatch_needs_no_second_upload(self):
        self.upload(NOW - timedelta(hours=2), NOW - timedelta(hours=2))
        for seconds in (0, 2):
            self.failed_upload(NOW - timedelta(seconds=seconds), "schema_mismatch")
        self.assertEqual(self.health(), ("stale", "import_failure"))

    def test_rejected_uploads_are_not_server_failures(self):
        self.upload(NOW - timedelta(hours=2), NOW - timedelta(hours=2))
        for minutes in (0, 30):
            self.failed_upload(NOW - timedelta(minutes=minutes), "invalid_batch")
        self.assertEqual(self.health()[0], "healthy")
