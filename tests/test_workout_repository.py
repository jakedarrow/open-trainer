"""Run only with TRAINER_TEST_DATABASE_URL: uses a disposable PostgreSQL schema."""

import os
import unittest
import uuid
from datetime import datetime, timezone

import psycopg2
from psycopg2 import sql
from psycopg2.extensions import make_dsn

from trainer import migrate
from trainer.db import (
    Database,
    AthleteRepository,
    LiftSetRepository,
    WorkoutRepository,
)
from trainer.workout_history import canonical_hevy_workout
from tests.test_workout_history import workout, TAXONOMY


@unittest.skipUnless(
    os.getenv("TRAINER_TEST_DATABASE_URL"), "Explicit test database required"
)
class TestWorkoutReplacement(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dsn = os.environ["TRAINER_TEST_DATABASE_URL"]
        cls.schema = "trainer_test_" + uuid.uuid4().hex
        conn = psycopg2.connect(cls.dsn)
        conn.autocommit = True
        with conn.cursor() as cur:
            cur.execute(sql.SQL("CREATE SCHEMA {} ").format(sql.Identifier(cls.schema)))
        conn.close()
        cls.addClassCleanup(cls.cleanup)
        scoped_dsn = make_dsn(cls.dsn, options=f"-csearch_path={cls.schema}")
        cls.db = Database(scoped_dsn)
        migrate.apply(cls.db)
        AthleteRepository(cls.db).upsert_athlete("alex", "Test")
        AthleteRepository(cls.db).upsert_athlete("other", "Other")

    @classmethod
    def cleanup(cls):
        if hasattr(cls, "db"):
            cls.db.close()
        conn = psycopg2.connect(cls.dsn)
        conn.autocommit = True
        with conn.cursor() as cur:
            cur.execute(
                sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(cls.schema))
            )
        conn.close()

    def test_replace_is_idempotent_removes_legacy_rows_and_rolls_back_on_error(self):
        repo = LiftSetRepository(self.db)
        _, sets = canonical_hevy_workout(workout(), TAXONOMY)
        legacy = dict(sets[0], external_id="legacy_bad_id")
        repo.upsert_lift_sets("alex", "hevy", [legacy])
        repo.upsert_lift_sets("other", "hevy", [legacy])
        repo.upsert_lift_sets("alex", "other_source", [legacy])
        self.assertEqual(repo.replace_workout_sets("alex", "hevy", "w1", sets), (3, 0))
        self.assertEqual(repo.replace_workout_sets("alex", "hevy", "w1", sets), (0, 3))
        broken = [dict(sets[0], reps="not-a-number")]
        with self.assertRaises(ValueError):
            repo.replace_workout_sets("alex", "hevy", "w1", broken)
        with self.db.get_cursor() as cur:
            cur.execute(
                "SELECT athlete_id,source,count(*) AS n FROM lift_set GROUP BY athlete_id,source"
            )
            counts = {(r["athlete_id"], r["source"]): r["n"] for r in cur.fetchall()}
        self.assertEqual(
            counts,
            {("alex", "hevy"): 3, ("alex", "other_source"): 1, ("other", "hevy"): 1},
        )
        # Source edits that remove a set must not leave a ghost behind.
        repo.replace_workout_sets("alex", "hevy", "w1", sets[:2])
        with self.db.get_cursor() as cur:
            cur.execute(
                "SELECT count(*) AS n FROM lift_set WHERE athlete_id='alex' AND source='hevy'"
            )
            self.assertEqual(cur.fetchone()["n"], 2)

    def test_running_filter_matches_healthkit_capitalization(self):
        repo = WorkoutRepository(self.db)
        now = datetime.now(timezone.utc)
        records = [
            dict(
                external_id=kind,
                workout_type=kind,
                start_time=now,
                end_time=now,
                duration_min=30,
            )
            for kind in ("Running", "running", "Cycling")
        ]
        repo.upsert_workouts("alex", "filter_test", records)
        found = repo.get_recent_workouts("alex", workout_type="running")
        self.assertEqual({w["workout_type"] for w in found}, {"Running", "running"})
