"""state_store: the only SQL against bot_state.

The SQL-shape tests always run. The concurrency tests need a real Postgres:
set STATE_STORE_TEST_DATABASE_URL to a throwaway database (CI starts one). They
work in a fresh schema they create and drop, so they never touch `public`.
"""

from contextlib import contextmanager
import copy
import json
import os
import threading
import time
import unittest
from pathlib import Path
from uuid import uuid4

from trainer import state_store
from trainer.state_store import StateStore


class Cursor:
    """Records SQL; answers SELECTs with `row` and UPDATEs with `rowcount`."""

    def __init__(self, row=None, rowcount=1):
        self.row, self.rowcount, self.calls = row, rowcount, []

    def execute(self, sql, params=None):
        self.calls.append((" ".join(sql.split()), params))

    def fetchone(self):
        return copy.deepcopy(self.row)


class DB:
    def __init__(self, cursor):
        self.cursor, self.transactions = cursor, 0

    @contextmanager
    def get_cursor(self):
        self.transactions += 1
        yield self.cursor


def enable_logging(test):
    """Job entry points tested elsewhere call logging.disable; undo it for one test."""
    import logging

    previous = logging.root.manager.disable
    logging.disable(logging.NOTSET)
    test.addCleanup(logging.disable, previous)


class Missing(Exception):
    pass


class SqlShapeTests(unittest.TestCase):
    def test_save_is_one_atomic_update_of_one_key(self):
        c = Cursor()
        state_store.save_key(c, "a", "sync_alerts_v1", {"x": 1})
        self.assertEqual(len(c.calls), 1)
        sql, params = c.calls[0]
        self.assertEqual(
            sql,
            "UPDATE bot_state SET state=jsonb_set(state, ARRAY[%s], %s::jsonb), "
            "updated_at=NOW() WHERE athlete_id=%s",
        )
        self.assertEqual(params, ("sync_alerts_v1", '{"x": 1}', "a"))

    def test_save_without_a_row_raises_the_callers_error(self):
        with self.assertRaisesRegex(Missing, "athlete_state_missing"):
            state_store.save_key(Cursor(rowcount=0), "a", "k", {}, Missing)
        with self.assertRaisesRegex(ValueError, "athlete_state_missing"):
            StateStore(DB(Cursor(rowcount=0)), "a").save("k", {})

    def test_whole_state_read_missing_row(self):
        with self.assertRaisesRegex(Missing, "athlete_state_missing"):
            state_store.read_state(Cursor(), "a", Missing)
        self.assertEqual(state_store.read_state(Cursor(), "a"), {})
        self.assertEqual(
            state_store.read_state(Cursor({"state": {"k": 1}}), "a"), {"k": 1}
        )

    def test_key_reads_default_to_empty(self):
        for row in (None, {"value": None}):
            c = Cursor(row)
            self.assertEqual(state_store.injury_phases(c, "a"), {})
            self.assertEqual(c.calls[0][1], ("injury_phases_v1", "a"))
            self.assertEqual(len(c.calls), 1)
        self.assertEqual(state_store.goals(Cursor({"value": {"v": 1}}), "a"), {"v": 1})
        self.assertEqual(
            state_store.checkins(Cursor(), "a"), {}
        )  # post_workout_review_v1

    def test_multi_path_reads_keep_their_missing_row_results(self):
        self.assertEqual(state_store.approved_programs(Cursor(), "a"), {})
        self.assertEqual(state_store.run_review_inputs(Cursor(), "a"), {})
        self.assertIsNone(state_store.plan_snapshot(Cursor(), "a"))
        with self.assertRaisesRegex(ValueError, "athlete_state_missing"):
            state_store.handoff_journal(Cursor(), "a", "journal")
        with self.assertRaisesRegex(Missing, "athlete_state_missing"):
            state_store.handoff_journal(Cursor(), "a", "journal", missing=Missing)

    def test_approved_week_is_the_current_week_or_none(self):
        self.assertIsNone(state_store.approved_week(Cursor(), "a"))
        self.assertIsNone(state_store.approved_week(Cursor({"approval": None}), "a"))
        c = Cursor({"approval": {"approval_id": "w1"}})
        self.assertEqual(state_store.approved_week(c, "a"), {"approval_id": "w1"})
        self.assertIn(
            "state->'approved_coaching_weeks'->(state->>'current_approved_coaching_week')",
            c.calls[0][0],
        )

    def test_scoped_job_and_review_roots_avoid_full_state_select(self):
        with self.assertRaisesRegex(Missing, "athlete_state_missing"):
            state_store.read_job_root(Cursor(), "a", "sync_alerts_v1", Missing)
        with self.assertRaisesRegex(Missing, "athlete_state_missing"):
            state_store.read_review_root(Cursor(), "a", Missing)
        self.assertEqual(
            state_store.read_job_root(Cursor(), "a", "sync_alerts_v1", None), {}
        )
        self.assertEqual(state_store.read_review_root(Cursor(), "a", None), {})

        c = Cursor(
            {
                "own": {"enabled": True},
                "has_review": True,
                "review_prefs": {"quiet_start": 22, "quiet_end": 8},
                "current_week": "2026-12-13",
                "week_status": "approved",
                "week_schedule": [
                    {"date": "2026-12-13", "zone": "America/Los_Angeles"}
                ],
                "tables_ready": False,
            }
        )
        root = state_store.read_job_root(c, "a", "sync_alerts_v1")
        self.assertNotIn("SELECT state,", c.calls[0][0])
        self.assertEqual(root["sync_alerts_v1"], {"enabled": True})
        self.assertEqual(
            root["post_workout_review_v1"], {"quiet_start": 22, "quiet_end": 8}
        )
        self.assertEqual(root["current_approved_coaching_week"], "2026-12-13")
        self.assertEqual(
            root["approved_coaching_weeks"]["2026-12-13"]["implementation_state"][
                "publication_receipt"
            ]["schedule"],
            [{"date": "2026-12-13", "zone": "America/Los_Angeles"}],
        )

        c2 = Cursor(
            {
                "has_review": True,
                "review_meta": {"version": 1, "outbox": {}},
                "has_sessions": False,
                "sync_alerts": {"incidents": {}},
                "has_current": False,
                "current_week": None,
                "tables_ready": False,
            }
        )
        rroot = state_store.read_review_root(c2, "a")
        self.assertNotIn("SELECT state,", c2.calls[0][0])
        self.assertEqual(rroot["post_workout_review_v1"], {"version": 1, "outbox": {}})
        self.assertEqual(rroot["sync_alerts_v1"], {"incidents": {}})
        self.assertNotIn("approved_coaching_weeks", rroot)

        for bad_key in (
            "post_workout_review_v1",
            "approved_coaching_weeks",
            "injury_phases_v1",
        ):
            with self.assertRaisesRegex(ValueError, "unsupported_job_root_key"):
                state_store.read_job_root(Cursor(), "a", bad_key)

    def test_handoff_journal_lock_omits_full_approval_blob(self):
        c = Cursor({"handoffs": [], "issues": {}, "approval_id": "w1"})
        state_store.handoff_journal(c, "a", "journal", lock=True)
        self.assertNotIn("AS approval,", c.calls[0][0])
        self.assertNotIn("AS approval ", c.calls[0][0])
        self.assertIn("AS approval_id", c.calls[0][0])

    def test_only_the_handoff_save_read_locks(self):
        row = {"handoffs": [], "issues": {}, "approval_id": None}
        c = Cursor(row)
        state_store.handoff_journal(c, "a", "journal")
        state_store.handoff_journal(c, "a", "journal", lock=True)
        self.assertNotIn("FOR UPDATE", c.calls[0][0])
        self.assertTrue(c.calls[1][0].endswith("FOR UPDATE"))
        self.assertEqual(
            c.calls[1][1], (["journal", "handoffs"], ["journal", "issues"], "a")
        )

    def test_merge_is_one_update_that_keeps_other_fields_of_the_key(self):
        c = Cursor()
        state_store.merge_key(c, "a", "journal", {"handoffs": []})
        self.assertEqual(len(c.calls), 1)
        self.assertIn("COALESCE(state->%s,'{}'::jsonb)||%s::jsonb", c.calls[0][0])
        self.assertEqual(c.calls[0][1], ("journal", "journal", '{"handoffs": []}', "a"))

    def test_locked_reads_under_for_update_and_replaces_in_the_same_transaction(self):
        c = Cursor({"state": {"k": 1}})
        db = DB(c)
        with StateStore(db, "a", Missing).locked() as tx:
            self.assertEqual(tx.state, {"k": 1})
            self.assertIs(tx.cursor, c)
            tx.replace({"k": 2})
        self.assertEqual(db.transactions, 1)
        self.assertTrue(c.calls[0][0].startswith("SELECT state, md5("))
        self.assertTrue(
            c.calls[0][0].endswith("FROM bot_state b WHERE athlete_id=%s FOR UPDATE")
        )
        self.assertEqual(
            c.calls[1],
            (
                "UPDATE bot_state SET state=%s::jsonb,updated_at=NOW() WHERE athlete_id=%s"
                " RETURNING to_regclass('bot_state_table_sync') IS NOT NULL AS tables_ready",
                ('{"k": 2}', "a"),
            ),
        )
        self.assertEqual(len(c.calls), 2)  # migration 008 not applied: no copy
        with self.assertRaisesRegex(Missing, "athlete_state_missing"):
            with StateStore(DB(Cursor()), "a", Missing).locked():
                self.fail("no row must not yield")


class TableCopyShapeTests(unittest.TestCase):
    """when a write copies into the tables, and that a failed copy can't undo it."""

    class Ready(Cursor):
        """Migration 008 applied; optionally fails the first INSERT."""

        def __init__(self, fail=False):
            super().__init__({"tables_ready": True})
            self.fail = fail

        def execute(self, sql, params=None):
            super().execute(sql, params)
            if self.fail and sql.lstrip().startswith("INSERT"):
                import psycopg2

                raise psycopg2.errors.CheckViolation("copy failed")

        def fetchall(self):
            return []

    def test_only_writes_to_a_group_ask_whether_the_tables_exist(self):
        c = Cursor()
        state_store.save_key(c, "a", "sync_alerts_v1", {})
        state_store.merge_key(c, "a", "agent_trainer_review_v1", {})
        self.assertTrue(all("RETURNING" not in sql for sql, _ in c.calls))
        for key in (
            "post_workout_review_v1",
            "injury_phases_v1",
            *state_store.PROGRAM_KEYS,
        ):
            c = Cursor()
            state_store.save_key(c, "a", key, {})
            self.assertEqual(len(c.calls), 1, key)  # not applied: nothing else runs
            self.assertTrue(c.calls[0][0].endswith("AS tables_ready"), key)

    def test_a_ready_write_copies_its_group_inside_a_savepoint(self):
        c = self.Ready()
        state_store.save_key(c, "a", "post_workout_review_v1", {"sessions": {}})
        sqls = [sql for sql, _ in c.calls]
        self.assertEqual(sqls[1], "SAVEPOINT bot_state_tables")
        self.assertEqual(sqls[-1], "RELEASE SAVEPOINT bot_state_tables")
        body = " ".join(sqls)
        self.assertIn("INSERT INTO checkin_session", body)
        self.assertNotIn("approved_program (", body)
        self.assertNotIn("injury_concern (", body)
        self.assertIn("INSERT INTO bot_state_table_sync", body)

    def test_a_whole_state_replace_copies_every_group(self):
        c = self.Ready()
        state_store.replace_state(c, "a", {})
        body = " ".join(sql for sql, _ in c.calls)
        for table in (
            "checkin_session",
            "approved_program",
            "injury_concern",
            "injury_concern_event",
        ):
            self.assertIn(f"INSERT INTO {table} ", body)

    def test_a_failed_copy_rolls_back_to_the_savepoint_and_keeps_the_write(self):
        c = self.Ready(fail=True)
        enable_logging(self)
        with self.assertLogs("trainer.state_store", "WARNING") as logs:
            state_store.save_key(c, "a", "injury_phases_v1", {"records": {}})
        sqls = [sql for sql, _ in c.calls]
        self.assertTrue(sqls[0].startswith("UPDATE bot_state"))
        rollback = sqls.index("ROLLBACK TO SAVEPOINT bot_state_tables")
        # Then the failure is noted on the sync row, in its own savepoint.
        self.assertTrue(
            sqls[rollback + 2].startswith("UPDATE bot_state_table_sync SET copy_error")
        )
        self.assertEqual(
            c.calls[rollback + 2][1], ("CheckViolation", "a", ["concerns"])
        )
        self.assertEqual(sqls[-1], "RELEASE SAVEPOINT bot_state_tables_note")
        self.assertIn("CheckViolation", logs.output[0])
        self.assertNotIn("records", logs.output[0])  # names the group, not the data


class MigratedStoreTests(unittest.TestCase):
    """Each store keeps its missing-row error and its write strategy."""

    def stores(self):
        from trainer.bodyweight import BodyweightStore
        from trainer.coaching_publication import PublicationError, PublicationStore
        from trainer.injury_phases import InjuryPhaseError, InjuryPhaseStore
        from trainer.post_workout_review import ReviewStore
        from trainer.sync_alerts import AlertStore
        from trainer.training_environment import (
            EnvironmentStore,
            TrainingEnvironmentError,
        )
        from trainer.training_strategy import StrategyError, StrategyStore

        return [
            (ReviewStore, "load", ValueError),
            (BodyweightStore, "load", ValueError),
            (AlertStore, "root", ValueError),
            (EnvironmentStore, "read", TrainingEnvironmentError),
            (StrategyStore, "read", StrategyError),
            (PublicationStore, "read", PublicationError),
            (
                lambda db, a: InjuryPhaseStore(db, a, library=[]),
                "read",
                InjuryPhaseError,
            ),
        ]

    def test_missing_row_keeps_each_stores_error_type(self):
        for make, method, error in self.stores():
            with self.subTest(store=getattr(make, "__name__", "InjuryPhaseStore")):
                with self.assertRaisesRegex(error, "athlete_state_missing"):
                    getattr(make(DB(Cursor()), "a"), method)()

    def test_key_savers_change_only_their_key(self):
        from trainer.bodyweight import KEY as WEIGHT, BodyweightStore
        from trainer.post_workout_review import STATE_KEY, ReviewStore
        from trainer.sync_alerts import KEY as ALERTS, AlertStore

        for store, key, merged in (
            (ReviewStore, STATE_KEY, True),
            (BodyweightStore, WEIGHT, True),
            (AlertStore, ALERTS, False),
        ):
            with self.subTest(store=store.__name__):
                c = Cursor({"value": None, "tables_ready": False})
                store(DB(c), "a").save({"v": 1})
                update = c.calls[-1]
                self.assertEqual(len(c.calls), 2 if merged else 1)
                if merged:
                    self.assertTrue(c.calls[0][0].endswith("FOR UPDATE"))
                self.assertTrue(
                    update[0].startswith("UPDATE bot_state SET state=jsonb_set")
                )
                self.assertEqual(update[1], (key, '{"v": 1}', "a"))
                with self.assertRaisesRegex(ValueError, "athlete_state_missing"):
                    store(DB(Cursor(rowcount=0)), "a").save({})

    def test_publication_rewrites_whole_state_under_lock(self):
        from trainer.coaching_publication import PublicationError, PublicationStore

        c = Cursor({"state": {"other": 1, "coaching_publication_v1": {}}})
        PublicationStore(DB(c), "a").mutate(
            lambda s: ({**s, "coaching_publication_v1": {"p": 1}}, "ok")
        )
        self.assertTrue(c.calls[0][0].endswith("FOR UPDATE"))
        self.assertEqual(
            json.loads(c.calls[1][1][0]),
            {"other": 1, "coaching_publication_v1": {"p": 1}},
        )
        c = Cursor({"state": {"other": 1}})
        with self.assertRaisesRegex(PublicationError, "unrelated_state_changed"):
            PublicationStore(DB(c), "a").mutate(lambda s: ({"other": 2}, "ok"))
        self.assertEqual(len(c.calls), 1)


URL = os.environ.get("STATE_STORE_TEST_DATABASE_URL")
MIGRATIONS = Path(__file__).resolve().parents[1] / "src/trainer/migrations"
MIGRATION = (
    MIGRATIONS / "003_add_bot_state.sql"
    if (MIGRATIONS / "003_add_bot_state.sql").exists()
    else None
)
TABLES_MIGRATION = (
    MIGRATIONS / "008_bot_state_tables.sql"
    if (MIGRATIONS / "008_bot_state_tables.sql").exists()
    else MIGRATIONS / "001_initial_schema.sql"
)


@unittest.skipUnless(URL, "requires STATE_STORE_TEST_DATABASE_URL (throwaway Postgres)")
class PostgresCase(unittest.TestCase):
    """A fresh schema with athlete and bot_state (migration 003) and one row 't'."""

    INITIAL = {"keep": {"v": 1}}

    def setUp(self):
        import psycopg2
        from psycopg2.extensions import make_dsn

        from trainer.db import Database

        self.schema = "state_store_test_" + uuid4().hex[:12]
        admin = psycopg2.connect(URL)
        admin.autocommit = True
        with admin.cursor() as c:
            c.execute(f"CREATE SCHEMA {self.schema}")
            c.execute(f"SET search_path={self.schema}")
            c.execute("CREATE TABLE athlete (athlete_id TEXT PRIMARY KEY)")
            # Same definition as migrations/003_add_bot_state.sql (or squashed 001).
            if MIGRATION is not None:
                c.execute(MIGRATION.read_text())
            else:
                c.execute(
                    "CREATE TABLE IF NOT EXISTS bot_state ("
                    "athlete_id TEXT PRIMARY KEY REFERENCES athlete(athlete_id) ON DELETE CASCADE, "
                    "state JSONB NOT NULL DEFAULT '{}'::jsonb, "
                    "updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW())"
                )
            c.execute("INSERT INTO athlete VALUES ('t')")
            c.execute(
                "INSERT INTO bot_state (athlete_id,state) VALUES ('t',%s::jsonb)",
                (json.dumps(self.INITIAL),),
            )
        self.admin = admin
        self.dsn = make_dsn(URL, options=f"-csearch_path={self.schema}")
        self.db = Database(self.dsn, maxconn=40)
        self.addCleanup(self.cleanup)
        self.prepare()

    def prepare(self):
        """Migration 008 isn't applied here."""

    def cleanup(self):
        self.db.close()
        with self.admin.cursor() as c:
            c.execute(f"DROP SCHEMA {self.schema} CASCADE")
        self.admin.close()

    def state(self):
        return StateStore(self.db, "t").state()

    def open_transaction(self):
        import psycopg2
        from psycopg2.extras import RealDictCursor

        conn = psycopg2.connect(self.dsn)
        self.addCleanup(conn.close)
        return conn, conn.cursor(cursor_factory=RealDictCursor)

    def run_blocked(self, target):
        """Start target in a thread; assert it is still waiting on the row lock."""
        errors = []

        def run():
            try:
                target()
            except Exception as exc:  # noqa: BLE001 - surfaced by finish()
                errors.append(exc)

        thread = threading.Thread(target=run)
        thread.errors = errors
        thread.start()
        time.sleep(0.5)
        self.assertEqual(errors, [])
        self.assertTrue(thread.is_alive(), "second writer should wait for the row lock")
        return thread

    def finish(self, thread):
        thread.join(10)
        self.assertFalse(thread.is_alive(), "second writer never finished")
        self.assertEqual(thread.errors, [])

    def raw(self):
        """bot_state's own value, read without state_store."""
        with self.admin.cursor() as c:
            c.execute(f"SELECT state FROM {self.schema}.bot_state WHERE athlete_id='t'")
            return c.fetchone()[0]

    def apply_tables_migration(self):
        with self.admin.cursor() as c:
            c.execute(f"SET search_path={self.schema}")
            c.execute(TABLES_MIGRATION.read_text())

    def status(self):
        with self.db.get_cursor() as c:
            return {d: s["status"] for d, s in state_store.table_status(c, "t").items()}


class ConcurrencyTests(PostgresCase):
    """Real row locks: what a fake cannot prove.

    Runs without migration 008, as production does until it is applied;
    TableConcurrencyTests reruns every test here with the tables in place.
    """

    def test_concurrent_saves_to_different_keys_both_survive(self):
        conn, c = self.open_transaction()
        state_store.save_key(c, "t", "sync_alerts_v1", {"from": "first"})
        # First save is uncommitted and holds the row; the second must wait, then
        # apply on top of the committed first save rather than an older copy.
        thread = self.run_blocked(
            lambda: StateStore(self.db, "t").save("bodyweight_v1", {"from": "second"})
        )
        conn.commit()
        self.finish(thread)
        self.assertEqual(
            self.state(),
            {
                "keep": {"v": 1},
                "sync_alerts_v1": {"from": "first"},
                "bodyweight_v1": {"from": "second"},
            },
        )

    def test_many_parallel_saves_lose_nothing(self):
        errors = []
        start = threading.Barrier(20)

        def save(i):
            try:
                start.wait()
                for round_ in range(5):
                    StateStore(self.db, "t").save(f"key_{i}", {"round": round_})
            except Exception as exc:  # noqa: BLE001 - surfaced below
                errors.append(exc)

        threads = [threading.Thread(target=save, args=(i,)) for i in range(20)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(30)
        self.assertEqual(errors, [])
        expected = {f"key_{i}": {"round": 4} for i in range(20)}
        expected["keep"] = {"v": 1}
        self.assertEqual(self.state(), expected)

    def test_whole_state_replace_under_lock_keeps_a_concurrent_save(self):
        # Publication/strategy/environment/injury phases write the whole value
        # back; the row lock is what keeps that from erasing a check-in save.
        done = threading.Event()
        with StateStore(self.db, "t").locked() as tx:
            thread = self.run_blocked(
                lambda: (
                    StateStore(self.db, "t").save("post_workout_review_v1", {"s": 1}),
                    done.set(),
                )
            )
            tx.replace({**tx.state, "coaching_publication_v1": {"p": 1}})
        self.finish(thread)
        self.assertTrue(done.is_set())
        self.assertEqual(
            self.state(),
            {
                "keep": {"v": 1},
                "coaching_publication_v1": {"p": 1},
                "post_workout_review_v1": {"s": 1},
            },
        )

    def test_locked_waits_for_an_uncommitted_save(self):
        conn, c = self.open_transaction()
        state_store.save_key(c, "t", "sync_alerts_v1", {"a": 1})
        seen = {}

        def lock_and_replace():
            with StateStore(self.db, "t").locked() as tx:
                seen.update(tx.state)
                tx.replace({**tx.state, "training_strategy_v1": {"r": 1}})

        thread = self.run_blocked(lock_and_replace)
        conn.commit()
        self.finish(thread)
        self.assertIn("sync_alerts_v1", seen)
        self.assertEqual(
            self.state(),
            {
                "keep": {"v": 1},
                "sync_alerts_v1": {"a": 1},
                "training_strategy_v1": {"r": 1},
            },
        )

    def test_merge_and_missing_row_against_real_sql(self):
        with self.db.get_cursor() as c:
            state_store.merge_key(c, "t", "keep", {"w": 2})
        self.assertEqual(self.state()["keep"], {"v": 1, "w": 2})
        with self.assertRaisesRegex(ValueError, "athlete_state_missing"):
            StateStore(self.db, "nobody").save("k", {})
        with self.assertRaisesRegex(Missing, "athlete_state_missing"):
            StateStore(self.db, "nobody", Missing).state()


class TableConcurrencyTests(ConcurrencyTests):
    """Every concurrency test above, with migration 008 applied and backfilled.

    Each test ends by reading the state, which here also checks that every table
    group still matches bot_state and is what the read returned.
    """

    def prepare(self):
        self.apply_tables_migration()
        with self.db.get_cursor() as c:
            state_store.backfill(c, "t")

    def state(self):
        read = super().state()
        self.assertEqual(read, self.raw())
        self.assertEqual(set(self.status().values()), {"in sync"})
        return read


def rich_state():
    """Every table group, with the awkward cases: exact decimals, non-ASCII text,
    nested arrays, nulls, and keys whose JSON order differs from insertion order."""
    session = {
        "id": "s1",
        "kind": "run",
        "local_day": "2026-12-09",
        "review_status": "answered",
        "feedback": {"effort": 6, "pain": None, "note": "café — knee ✓"},
        "duration_min": 32.50,
        "aliases": ["hevy:1", "apple:2"],
    }
    week = {
        "approval_id": "alex-2026-12-09-abc",
        "status": "approved",
        "approved_at": "2026-12-09T08:00:00+00:00",
        "plan": {"days": [{"day": "Mon", "sessions": [{"load": 1.25}]}]},
        "implementation_state": {
            "publication_receipt": {
                "schedule": [{"date": "2026-12-09", "zone": "America/Los_Angeles"}]
            }
        },
    }
    return {
        "keep": {"v": 1},
        "sync_alerts_v1": {"incidents": {}},
        "post_workout_review_v1": {
            "version": 1,
            "channel_id": "ch1",
            "user_id": "u1",
            "cursor": "100",
            "quiet_start": 22,
            "quiet_end": 8,
            "outbox": {"m1": {"text": "hi"}},
            "sessions": {
                "s1": session,
                "a-much-longer-session-id": {**session, "id": "s2", "kind": "lift"},
                "s0": {**session, "id": "s0", "review_status": None},
            },
        },
        "approved_coaching_weeks": {
            "2026-12-09": week,
            "2026-11-27": {**week, "approval_id": "alex-2026-11-27-def"},
        },
        "current_approved_coaching_week": "2026-12-09",
        "approved_program_history_v1": {
            "alex-2026-11-22-old": {**week, "approval_id": "alex-2026-11-22-old"}
        },
        "coaching_publication_v1": {"pending": {"approval_id": "next"}},
        "athlete_goals_v1": {"macrocycle_plan": {"block": "base"}},
        "training_strategy_v1": {"ledger": [1, 2]},
        "agent_trainer_review_v1": {"handoffs": [{"n": 1}], "issues": {}},
        "injury_phases_v1": {
            "records": {
                "left_elbow": {
                    "concern_id": "left_elbow",
                    "phase": "protect",
                    "region": "elbow_joint",
                    "side": "left",
                    "loads": [],
                },
                "right_ankle": {
                    "concern_id": "right_ankle",
                    "phase": "cleared",
                    "region": "ankle_joint",
                    "side": "right",
                },
            },
            "history": [
                {"concern_id": "right_ankle", "action": "advance", "at": "2026-11-01"},
                {"concern_id": "left_elbow", "action": "start", "at": "2026-11-20"},
                {"concern_id": "right_ankle", "action": "clear", "at": "2026-12-01"},
            ],
        },
    }


class BackfillTests(PostgresCase):
    """Backfill copies without changing bot_state, and reads then return the same data."""

    INITIAL = rich_state()

    def reads(self):
        """What every state_store read returns, through one transaction."""
        with self.db.get_cursor() as c:
            return {
                "state": state_store.read_state(c, "t"),
                "phases": state_store.injury_phases(c, "t"),
                "checkins": state_store.checkins(c, "t"),
                "weeks": state_store.read_key(c, "t", "approved_coaching_weeks"),
                "week": state_store.approved_week(c, "t"),
                "programs": state_store.approved_programs(c, "t"),
                "runs": state_store.run_review_inputs(c, "t"),
                "plan": state_store.plan_snapshot(c, "t"),
                "journal": state_store.handoff_journal(
                    c, "t", "agent_trainer_review_v1", lock=True
                ),
                "job_root": state_store.read_job_root(c, "t", "sync_alerts_v1"),
                "review_root": state_store.read_review_root(c, "t"),
                "locked": state_store.lock_state(c, "t"),
            }

    def backfill(self, dry_run=False):
        from trainer.commands.backfill_bot_state_tables import run

        lines = []
        code = run(self.db, dry_run, out=lines.append)
        return code, json.loads(lines[0])

    def test_dry_run_reports_counts_and_writes_nothing(self):
        code, report = self.backfill(dry_run=True)
        self.assertEqual((code, report["migration_008_applied"]), (0, False))
        self.assertEqual(
            {d: s["status"] for d, s in report["athletes"]["t"].items()},
            dict.fromkeys(state_store.DOMAINS, "tables missing"),
        )
        self.assertEqual(self.backfill()[0], 2)  # the real run refuses
        self.apply_tables_migration()
        code, report = self.backfill(dry_run=True)
        groups = report["athletes"]["t"]
        self.assertEqual(groups["sessions"]["counts"], {"check-in sessions": 3})
        self.assertEqual(
            groups["programs"]["counts"], {"approved weeks": 2, "program history": 1}
        )
        self.assertEqual(
            groups["concerns"]["counts"], {"concerns": 2, "concern events": 3}
        )
        self.assertEqual(
            self.status(), dict.fromkeys(state_store.DOMAINS, "not copied")
        )
        with self.admin.cursor() as c:
            c.execute("SELECT count(*) FROM checkin_session")
            self.assertEqual(c.fetchone()[0], 0)

    def test_backfill_then_read_returns_what_bot_state_returns(self):
        self.apply_tables_migration()
        before_raw = self.raw()
        before = self.reads()  # no copy yet: all from bot_state
        self.assertEqual(before["state"], before_raw)
        code, report = self.backfill()
        self.assertEqual(code, 0)
        self.assertEqual(
            {d: s["status"] for d, s in report["athletes"]["t"].items()},
            dict.fromkeys(state_store.DOMAINS, "in sync"),
        )
        self.assertEqual(self.raw(), before_raw)  # bot_state itself is untouched
        after = self.reads()
        self.assertEqual(after, before)
        # Same key order too, so anything iterating the dicts sees the same thing.
        self.assertEqual(json.dumps(after["state"]), json.dumps(before_raw))
        self.assertEqual(after["week"]["approval_id"], "alex-2026-12-09-abc")
        self.assertEqual(after["journal"]["approval_id"], "alex-2026-12-09-abc")
        self.assertEqual(after["plan"]["approval"], after["week"])
        from datetime import datetime, timezone
        from trainer.post_workout_review import previous_approved, upload_gap_alerted
        from trainer.trainer_core import approved, zone_at

        moment = datetime(2026, 12, 9, 18, 0, tzinfo=timezone.utc)
        self.assertEqual(
            after["review_root"]["post_workout_review_v1"],
            after["state"]["post_workout_review_v1"],
        )
        self.assertEqual(approved(after["review_root"]), approved(after["state"]))
        self.assertEqual(
            previous_approved(after["review_root"]), previous_approved(after["state"])
        )
        self.assertEqual(
            upload_gap_alerted(after["review_root"]),
            upload_gap_alerted(after["state"]),
        )
        self.assertEqual(
            after["job_root"]["sync_alerts_v1"], after["state"]["sync_alerts_v1"]
        )
        self.assertEqual(
            after["job_root"]["post_workout_review_v1"],
            {
                "channel_id": "ch1",
                "user_id": "u1",
                "cursor": "100",
                "quiet_start": 22,
                "quiet_end": 8,
            },
        )
        self.assertEqual(
            zone_at(approved(after["job_root"]), moment),
            zone_at(approved(after["state"]), moment),
        )
        # Rerunning changes nothing.
        self.assertEqual(self.backfill()[0], 0)
        self.assertEqual(self.reads(), before)

    def test_the_tables_hold_real_rows_and_reads_come_from_them(self):
        self.apply_tables_migration()
        self.backfill()
        with self.admin.cursor() as c:
            c.execute(
                "SELECT session_id, kind, review_status FROM checkin_session ORDER BY 1"
            )
            self.assertEqual(
                c.fetchall(),
                [
                    ("a-much-longer-session-id", "lift", "answered"),
                    ("s0", "run", None),
                    ("s1", "run", "answered"),
                ],
            )
            c.execute(
                "SELECT position, concern_id, action FROM injury_concern_event ORDER BY 1"
            )
            self.assertEqual(
                c.fetchall(),
                [
                    (0, "right_ankle", "advance"),
                    (1, "left_elbow", "start"),
                    (2, "right_ankle", "clear"),
                ],
            )
            c.execute("SELECT concern_id, phase FROM injury_concern ORDER BY 1")
            self.assertEqual(
                c.fetchall(), [("left_elbow", "protect"), ("right_ankle", "cleared")]
            )
            c.execute(
                "SELECT slot, program_key, approval_id FROM approved_program ORDER BY 1, 2"
            )
            self.assertEqual(
                c.fetchall(),
                [
                    ("history", "alex-2026-11-22-old", "alex-2026-11-22-old"),
                    ("week", "2026-11-27", "alex-2026-11-27-def"),
                    ("week", "2026-12-09", "alex-2026-12-09-abc"),
                ],
            )
            # Change rows behind state_store's back: reads show them, proving they
            # read the tables (the md5 still matches bot_state, so they trust them).
            c.execute(
                'UPDATE checkin_session SET body = body || \'{"note": "from table"}\' '
                "WHERE session_id='s1'"
            )
            c.execute(
                "UPDATE approved_program SET body = jsonb_set(body, "
                "'{approval_id}', '\"from-table-id\"') "
                "WHERE slot='week' AND program_key='2026-12-09'"
            )
            c.execute(
                "UPDATE approved_program SET body = jsonb_set(body, "
                "'{implementation_state,publication_receipt,schedule,0,zone}', "
                "'\"America/Chicago\"') "
                "WHERE slot='week' AND program_key='2026-12-09'"
            )
        r = self.reads()
        self.assertEqual(r["checkins"]["sessions"]["s1"]["note"], "from table")
        self.assertEqual(
            r["review_root"]["post_workout_review_v1"]["sessions"]["s1"]["note"],
            "from table",
        )
        self.assertEqual(r["week"]["approval_id"], "from-table-id")
        self.assertEqual(r["plan"]["approval"]["approval_id"], "from-table-id")
        self.assertEqual(r["journal"]["approval_id"], "from-table-id")
        self.assertEqual(
            r["review_root"]["approved_coaching_weeks"]["2026-12-09"]["approval_id"],
            "from-table-id",
        )
        self.assertEqual(
            r["job_root"]["approved_coaching_weeks"]["2026-12-09"][
                "implementation_state"
            ]["publication_receipt"]["schedule"][0]["zone"],
            "America/Chicago",
        )
        # The dry run catches hand edits, and a backfill puts bot_state's data back.
        self.assertEqual(self.status()["sessions"], "differs")
        self.assertEqual(self.status()["programs"], "differs")
        self.backfill()
        self.assertEqual(set(self.status().values()), {"in sync"})
        self.assertNotIn("note", self.reads()["checkins"]["sessions"]["s1"])

    def test_a_write_by_older_code_falls_back_until_the_next_copy(self):
        self.apply_tables_migration()
        self.backfill()
        # Code from before this change writes bot_state only.
        with self.admin.cursor() as c:
            c.execute(
                f"UPDATE {self.schema}.bot_state SET state = jsonb_set(state, "
                "'{post_workout_review_v1,sessions,s9}', '{\"id\": \"s9\"}')"
            )
        self.assertEqual(self.status()["sessions"], "stale")
        stale_reads = self.reads()
        self.assertEqual(stale_reads["state"], self.raw())
        self.assertIn("s9", stale_reads["checkins"]["sessions"])
        self.assertIn(
            "s9", stale_reads["review_root"]["post_workout_review_v1"]["sessions"]
        )
        # The next write through state_store copies the group again.
        with self.db.get_cursor() as c:
            review = state_store.checkins(c, "t")
            review["sessions"]["s10"] = {"id": "s10"}
            state_store.save_key(c, "t", "post_workout_review_v1", review)
        self.assertEqual(set(self.status().values()), {"in sync"})
        self.assertEqual(self.reads()["state"], self.raw())
        self.assertTrue({"s9", "s10"} <= set(self.reads()["checkins"]["sessions"]))
        # Stale programs also fall back cleanly for scoped job/review reads.
        with self.admin.cursor() as c:
            c.execute(
                f"UPDATE {self.schema}.bot_state SET state = jsonb_set(state, "
                "'{approved_coaching_weeks,2026-12-09,implementation_state,publication_receipt,schedule,0,zone}', "
                "'\"America/New_York\"')"
            )
        self.assertEqual(self.status()["programs"], "stale")
        stale_prog = self.reads()
        self.assertEqual(
            stale_prog["job_root"]["approved_coaching_weeks"]["2026-12-09"][
                "implementation_state"
            ]["publication_receipt"]["schedule"][0]["zone"],
            "America/New_York",
        )
        self.assertEqual(
            stale_prog["review_root"]["approved_coaching_weeks"]["2026-12-09"][
                "implementation_state"
            ]["publication_receipt"]["schedule"][0]["zone"],
            "America/New_York",
        )

    def test_a_failed_copy_keeps_the_write_and_reads_fall_back(self):
        self.apply_tables_migration()
        self.backfill()
        with self.admin.cursor() as c:
            c.execute(
                f"ALTER TABLE {self.schema}.checkin_session "
                "ADD CONSTRAINT no_boom CHECK (session_id <> 'boom')"
            )
        enable_logging(self)
        with self.assertLogs("trainer.state_store", "WARNING"):
            with self.db.get_cursor() as c:
                review = state_store.checkins(c, "t")
                review["sessions"]["boom"] = {"id": "boom"}
                state_store.save_key(c, "t", "post_workout_review_v1", review)
        self.assertIn("boom", self.raw()["post_workout_review_v1"]["sessions"])
        self.assertEqual(self.status()["sessions"], "stale")
        with self.db.get_cursor() as c:
            report = state_store.table_status(c, "t")
        self.assertEqual(report["sessions"]["last_copy_error"], "CheckViolation")
        self.assertIn("boom", self.reads()["checkins"]["sessions"])
        with self.admin.cursor() as c:
            c.execute(
                f"ALTER TABLE {self.schema}.checkin_session DROP CONSTRAINT no_boom"
            )
        self.backfill()
        self.assertEqual(set(self.status().values()), {"in sync"})
        self.assertEqual(self.reads()["state"], self.raw())

    def test_odd_shapes_stay_exact(self):
        # Not objects/arrays where tables expect them, a JSON null and an absent key.
        odd = {
            "keep": 1,
            "post_workout_review_v1": {"sessions": []},
            "injury_phases_v1": {"records": None, "history": {"not": "a list"}},
            "approved_coaching_weeks": {},
            "approved_program_history_v1": None,
        }
        with self.admin.cursor() as c:
            c.execute(
                f"UPDATE {self.schema}.bot_state SET state=%s::jsonb",
                (json.dumps(odd),),
            )
        self.apply_tables_migration()
        self.assertEqual(self.backfill()[0], 0)
        self.assertEqual(self.reads()["state"], odd)
        self.assertNotIn("current_approved_coaching_week", self.reads()["state"])
        self.assertIsNone(self.reads()["week"])

    def test_backfill_waits_for_an_uncommitted_write(self):
        self.apply_tables_migration()
        conn, c = self.open_transaction()
        review = state_store.checkins(c, "t")
        review["sessions"]["late"] = {"id": "late"}
        state_store.save_key(c, "t", "post_workout_review_v1", review)
        thread = self.run_blocked(self.backfill)
        conn.commit()
        self.finish(thread)
        self.assertEqual(set(self.status().values()), {"in sync"})
        self.assertIn("late", self.reads()["checkins"]["sessions"])

    def test_concurrent_writers_to_every_group_keep_the_tables_in_sync(self):
        self.apply_tables_migration()
        self.backfill()
        errors = []
        start = threading.Barrier(12)

        def checkins(i):
            # Under the row lock, like scripts/discord_history.py: no session lost.
            for round_ in range(4):
                with StateStore(self.db, "t").locked() as tx:
                    review = tx.state["post_workout_review_v1"]
                    review["sessions"][f"t{i}-{round_}"] = {"round": round_}
                    state_store.save_key(
                        tx.cursor, "t", "post_workout_review_v1", review
                    )

        def publish(i):
            for round_ in range(4):
                with StateStore(self.db, "t").locked() as tx:
                    state = tx.state
                    state["approved_coaching_weeks"][f"w{i}"] = {"round": round_}
                    state["injury_phases_v1"]["history"].append(
                        {"by": i, "round": round_}
                    )
                    tx.replace(state)

        def other(i):
            for round_ in range(4):
                StateStore(self.db, "t").save(f"key_{i}", {"round": round_})

        def guarded(fn, i):
            try:
                start.wait()
                fn(i)
            except Exception as exc:  # noqa: BLE001 - surfaced below
                errors.append(exc)

        threads = [
            threading.Thread(target=guarded, args=(fn, i))
            for i, fn in enumerate([checkins] * 4 + [publish] * 4 + [other] * 4)
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(60)
        self.assertEqual(errors, [])
        raw = self.raw()
        self.assertEqual(set(self.status().values()), {"in sync"})
        self.assertEqual(self.reads()["state"], raw)
        self.assertEqual(len(raw["injury_phases_v1"]["history"]), 3 + 4 * 4)
        self.assertTrue(
            {f"w{i}" for i in range(4, 8)} <= set(raw["approved_coaching_weeks"])
        )
        self.assertTrue({f"key_{i}" for i in range(8, 12)} <= set(raw))
        written = {f"t{i}-{r}" for i in range(4) for r in range(4)}
        self.assertTrue(written <= set(raw["post_workout_review_v1"]["sessions"]))
        with self.admin.cursor() as c:
            c.execute(f"SELECT session_id FROM {self.schema}.checkin_session")
            self.assertTrue(written <= {r[0] for r in c.fetchall()})

    def test_a_shallow_merge_into_a_group_copies_it_too(self):
        self.apply_tables_migration()
        self.backfill()
        with self.db.get_cursor() as c:
            state_store.merge_key(
                c, "t", "injury_phases_v1", {"records": {"new": {"phase": "protect"}}}
            )
        self.assertEqual(set(self.status().values()), {"in sync"})
        self.assertEqual(
            self.reads()["phases"]["records"], {"new": {"phase": "protect"}}
        )
        self.assertEqual(self.reads()["state"], self.raw())


class MissingRowTests(PostgresCase):
    """A fresh install: setup creates the athlete row, nothing creates bot_state."""

    def setUp(self):
        super().setUp()
        with self.admin.cursor() as c:
            c.execute(f"INSERT INTO {self.schema}.athlete VALUES ('fresh')")

    def test_locked_without_create_still_reports_missing(self):
        with self.assertRaises(Missing):
            with StateStore(self.db, "fresh", Missing).locked():
                pass

    def test_locked_with_create_starts_from_empty_state(self):
        with StateStore(self.db, "fresh", Missing, create=True).locked() as tx:
            self.assertEqual(tx.state, {})
            tx.replace({"bodyweight_v1": {"entries": {}}})
        self.assertEqual(
            StateStore(self.db, "fresh").state(), {"bodyweight_v1": {"entries": {}}}
        )

    def test_create_leaves_an_existing_row_alone(self):
        with StateStore(self.db, "t", create=True).locked() as tx:
            self.assertEqual(tx.state, self.INITIAL)
        self.assertEqual(self.raw(), self.INITIAL)

    def test_create_for_unknown_athlete_reports_missing(self):
        with self.assertRaises(Missing):
            with StateStore(self.db, "nobody", Missing, create=True).locked():
                pass
