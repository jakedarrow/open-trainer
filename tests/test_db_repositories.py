"""Workout upserts and payload retention on real Postgres.

Each class gets its own disposable schema in a throwaway database. CI sets
STATE_STORE_TEST_DATABASE_URL for its postgres service; TRAINER_TEST_DATABASE_URL
works locally too. Never point either at Neon.
"""

import os
import unittest
import uuid
from datetime import datetime, timedelta, timezone

URL = os.getenv("TRAINER_TEST_DATABASE_URL") or os.getenv(
    "STATE_STORE_TEST_DATABASE_URL"
)


@unittest.skipUnless(URL, "requires a throwaway Postgres test database URL")
class RepositoryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import psycopg2
        from psycopg2 import sql
        from psycopg2.extensions import make_dsn

        from trainer import migrate
        from trainer.db import AthleteRepository, Database

        cls.schema = "db_repo_test_" + uuid.uuid4().hex[:12]
        admin = psycopg2.connect(URL)
        admin.autocommit = True
        with admin.cursor() as cur:
            cur.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(cls.schema)))
        cls.admin = admin
        cls.addClassCleanup(cls.cleanup)
        dsn = make_dsn(URL, options=f"-csearch_path={cls.schema}")
        cls.db = Database(dsn)
        migrate.apply(cls.db)
        athletes = AthleteRepository(cls.db)
        athletes.upsert_athlete("a1", "Athlete One")
        athletes.upsert_athlete("a2", "Athlete Two")

    @classmethod
    def cleanup(cls):
        from psycopg2 import sql

        if hasattr(cls, "db"):
            cls.db.close()
        with cls.admin.cursor() as cur:
            cur.execute(
                sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(cls.schema))
            )
        cls.admin.close()

    @staticmethod
    def workout(external_id, minutes=45.0):
        now = datetime.now(timezone.utc)
        return {
            "external_id": external_id,
            "workout_type": "running",
            "start_time": now,
            "end_time": now,
            "duration_min": minutes,
            "distance_meters": 8000.0,
        }

    def test_workouts_are_scoped_to_their_athlete(self):
        from trainer.db import WorkoutRepository

        repo = WorkoutRepository(self.db)
        repo.upsert_workouts("a1", "apple_health", [self.workout("w_a1")])
        repo.upsert_workouts("a2", "apple_health", [self.workout("w_a2")])

        def ids(athlete):
            return {w["external_id"] for w in repo.get_recent_workouts(athlete, days=7)}

        self.assertIn("w_a1", ids("a1"))
        self.assertNotIn("w_a2", ids("a1"))
        self.assertIn("w_a2", ids("a2"))
        self.assertNotIn("w_a1", ids("a2"))

    def test_reupserting_a_workout_updates_it_instead_of_duplicating(self):
        from trainer.db import WorkoutRepository

        repo = WorkoutRepository(self.db)
        self.assertEqual(
            repo.upsert_workouts("a1", "apple_health", [self.workout("w_dedup")]),
            (1, 0),
        )
        self.assertEqual(
            repo.upsert_workouts(
                "a1", "apple_health", [self.workout("w_dedup", minutes=32.5)]
            ),
            (0, 1),
        )
        with self.db.get_cursor() as cur:
            cur.execute(
                "SELECT count(*) AS n, max(duration_min) AS minutes FROM workout "
                "WHERE athlete_id='a1' AND external_id='w_dedup'"
            )
            row = cur.fetchone()
        self.assertEqual(row["n"], 1)
        self.assertEqual(float(row["minutes"]), 32.5)

    def test_effort_scores_are_stored_separately_and_blank_stays_null(self):
        """Apple's estimate and the athlete's Watch rating; a later sync without a
        score never erases one, and a workout with no score stays NULL, not 0."""
        from trainer.db import WorkoutRepository

        repo = WorkoutRepository(self.db)
        scored = {
            **self.workout("w_effort"),
            "effort_score_estimated": 6.0,
            "effort_score_user": 7.0,
        }
        repo.upsert_workouts(
            "a1", "apple_health", [scored, self.workout("w_no_effort")]
        )
        repo.upsert_workouts("a1", "apple_health", [self.workout("w_effort")])
        with self.db.get_cursor() as cur:
            cur.execute(
                "SELECT external_id, effort_score_estimated, effort_score_user FROM workout "
                "WHERE athlete_id='a1' AND external_id IN ('w_effort','w_no_effort')"
            )
            rows = {r["external_id"]: r for r in cur.fetchall()}
        self.assertEqual(float(rows["w_effort"]["effort_score_estimated"]), 6.0)
        self.assertEqual(float(rows["w_effort"]["effort_score_user"]), 7.0)
        self.assertIsNone(rows["w_no_effort"]["effort_score_estimated"])
        self.assertIsNone(rows["w_no_effort"]["effort_score_user"])

    def test_rereading_hevy_sets_adds_no_duplicates(self):
        """What the legacy Hevy re-sync check relied on: rows_new 2, then 0."""
        from trainer.db import LiftSetRepository

        repo = LiftSetRepository(self.db)
        now = datetime.now(timezone.utc)
        sets = [
            {
                "external_id": f"w1:{i}",
                "workout_external_id": "w1",
                "exercise_id": "ex_bench_press",
                "weight_kg": 102.0583,
                "reps": 5,
                "set_order": i,
                "performed_at": now,
            }
            for i in (1, 2)
        ]
        self.assertEqual(repo.upsert_lift_sets("a1", "hevy", sets), (2, 0))
        self.assertEqual(repo.upsert_lift_sets("a1", "hevy", sets), (0, 2))
        with self.db.get_cursor() as cur:
            cur.execute(
                "SELECT count(*) AS n FROM lift_set "
                "WHERE athlete_id='a1' AND workout_external_id='w1'"
            )
            self.assertEqual(cur.fetchone()["n"], 2)

    def test_cleanup_prunes_only_expired_raw_payloads(self):
        from trainer.sync_service import SyncService

        now = datetime.now(timezone.utc)
        with self.db.get_cursor() as cur:
            cur.execute(
                "INSERT INTO raw_payload (athlete_id, source, payload, created_at, "
                "expires_at) VALUES ('a2', 'hevy', '{\"v\": 1}'::jsonb, %s, %s), "
                "('a2', 'hevy', '{\"v\": 2}'::jsonb, %s, %s)",
                (
                    now - timedelta(days=100),
                    now - timedelta(days=10),
                    now,
                    now + timedelta(days=80),
                ),
            )
        service = SyncService(self.db)
        self.assertEqual(service.cleanup_expired_payloads(), 1)
        with self.db.get_cursor() as cur:
            cur.execute(
                "SELECT payload->>'v' AS v FROM raw_payload WHERE athlete_id='a2'"
            )
            self.assertEqual([r["v"] for r in cur.fetchall()], ["2"])


if __name__ == "__main__":
    unittest.main()
