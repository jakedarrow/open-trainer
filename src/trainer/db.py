"""
db.py
-----
Core Database Access & Repository Layer for the AI Personal Fitness Trainer.

Features:
1. Multi-tenant isolation: every single query requires an explicit `athlete_id`.
2. Connection pooling & transaction management via psycopg2.
3. Clean repository interfaces for:
   - Athlete & Source Connections
   - Sync Runs & Raw Payloads
   - Canonical Workouts & Lift Sets
   - Daily Metrics (Wide format)
   - Canonical Injury Signals
   - Versioned Intakes & Programs
"""

import os
import json
from contextlib import contextmanager
from datetime import date
from typing import Dict, Any, Optional, List, Tuple
from dotenv import load_dotenv

from psycopg2.extras import RealDictCursor
from psycopg2.pool import ThreadedConnectionPool
from trainer import settings

# Resolve the same connection regardless of which entry point imports db first.
# Explicit process environment settings take precedence over the local .env file.
load_dotenv(settings.env_file())

DEFAULT_DATABASE_URL = os.environ.get(
    "DATABASE_URL",
    f"postgresql://{os.environ.get('USER', 'postgres')}@localhost:5432/personaltrainer",
)


class Database:
    """Manages PostgreSQL connection pool & transaction context."""

    def __init__(
        self, database_url: Optional[str] = None, minconn: int = 1, maxconn: int = 10
    ):
        self.database_url = database_url or DEFAULT_DATABASE_URL
        self.minconn = minconn
        self.maxconn = maxconn
        self._pool: Optional[ThreadedConnectionPool] = None

    def _get_pool(self) -> ThreadedConnectionPool:
        if self._pool is None or self._pool.closed:
            self._pool = ThreadedConnectionPool(
                self.minconn, self.maxconn, dsn=self.database_url
            )
        return self._pool

    @contextmanager
    def get_connection(self):
        pool = self._get_pool()
        conn = pool.getconn()
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            pool.putconn(conn)

    @contextmanager
    def get_cursor(self, cursor_factory=RealDictCursor):
        with self.get_connection() as conn:
            with conn.cursor(cursor_factory=cursor_factory) as cur:
                yield cur

    def close(self):
        """Closes all connections in the pool."""
        if self._pool and not self._pool.closed:
            self._pool.closeall()


# Global default database instance
_DEFAULT_DB: Optional[Database] = None


def get_db(database_url: Optional[str] = None) -> Database:
    global _DEFAULT_DB
    if database_url:
        return Database(database_url)
    if _DEFAULT_DB is None:
        _DEFAULT_DB = Database()
    return _DEFAULT_DB


# ---------------------------------------------------------------------------
# Repositories
# ---------------------------------------------------------------------------


class AthleteRepository:
    def __init__(self, db: Optional[Database] = None):
        self.db = db or get_db()

    def upsert_athlete(
        self,
        athlete_id: str,
        name: str,
        dob: Optional[date] = None,
        sex: Optional[str] = None,
        height_cm: Optional[float] = None,
        home_tz: str = "America/Los_Angeles",
        current_tz: str = "America/Los_Angeles",
        unit_pref: str = "imperial",
    ) -> Dict[str, Any]:
        query = """
            INSERT INTO athlete (
                athlete_id, name, dob, sex, height_cm, home_tz, current_tz, unit_pref, updated_at
            ) VALUES (
                %(athlete_id)s, %(name)s, %(dob)s, %(sex)s, %(height_cm)s, %(home_tz)s, %(current_tz)s, %(unit_pref)s, NOW()
            )
            ON CONFLICT (athlete_id) DO UPDATE SET
                name = EXCLUDED.name,
                dob = COALESCE(EXCLUDED.dob, athlete.dob),
                sex = COALESCE(EXCLUDED.sex, athlete.sex),
                height_cm = COALESCE(EXCLUDED.height_cm, athlete.height_cm),
                home_tz = EXCLUDED.home_tz,
                current_tz = EXCLUDED.current_tz,
                unit_pref = EXCLUDED.unit_pref,
                updated_at = NOW()
            RETURNING *;
        """
        with self.db.get_cursor() as cur:
            cur.execute(
                query,
                {
                    "athlete_id": athlete_id,
                    "name": name,
                    "dob": dob,
                    "sex": sex,
                    "height_cm": height_cm,
                    "home_tz": home_tz,
                    "current_tz": current_tz,
                    "unit_pref": unit_pref,
                },
            )
            return dict(cur.fetchone())

    def get_athlete(self, athlete_id: str) -> Optional[Dict[str, Any]]:
        with self.db.get_cursor() as cur:
            cur.execute("SELECT * FROM athlete WHERE athlete_id = %s;", (athlete_id,))
            row = cur.fetchone()
            return dict(row) if row else None

    def update_current_tz(self, athlete_id: str, current_tz: str) -> bool:
        with self.db.get_cursor() as cur:
            cur.execute(
                "UPDATE athlete SET current_tz = %s, updated_at = NOW() WHERE athlete_id = %s;",
                (current_tz, athlete_id),
            )
            return cur.rowcount > 0


class SourceConnectionRepository:
    def __init__(self, db: Optional[Database] = None):
        self.db = db or get_db()

    def upsert_connection(
        self,
        athlete_id: str,
        source_type: str,
        credentials_enc: Optional[str] = None,
        status: str = "active",
        metadata: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        query = """
            INSERT INTO source_connection (
                athlete_id, source_type, credentials_enc, status, metadata, updated_at
            ) VALUES (
                %(athlete_id)s, %(source_type)s, %(credentials_enc)s, %(status)s, %(metadata)s, NOW()
            )
            ON CONFLICT (athlete_id, source_type) DO UPDATE SET
                credentials_enc = COALESCE(EXCLUDED.credentials_enc, source_connection.credentials_enc),
                status = EXCLUDED.status,
                metadata = source_connection.metadata || EXCLUDED.metadata,
                updated_at = NOW()
            RETURNING *;
        """
        with self.db.get_cursor() as cur:
            cur.execute(
                query,
                {
                    "athlete_id": athlete_id,
                    "source_type": source_type,
                    "credentials_enc": credentials_enc,
                    "status": status,
                    "metadata": json.dumps(metadata or {}),
                },
            )
            return dict(cur.fetchone())

    def update_last_success(self, athlete_id: str, source_type: str) -> None:
        with self.db.get_cursor() as cur:
            cur.execute(
                """
                UPDATE source_connection
                SET last_success_at = NOW(), status = 'active', updated_at = NOW()
                WHERE athlete_id = %s AND source_type = %s;
            """,
                (athlete_id, source_type),
            )

    def get_connection(
        self, athlete_id: str, source_type: str
    ) -> Optional[Dict[str, Any]]:
        with self.db.get_cursor() as cur:
            cur.execute(
                "SELECT * FROM source_connection WHERE athlete_id = %s AND source_type = %s;",
                (athlete_id, source_type),
            )
            row = cur.fetchone()
            return dict(row) if row else None


class SyncRunRepository:
    def __init__(self, db: Optional[Database] = None):
        self.db = db or get_db()

    def start_sync_run(
        self, athlete_id: str, source: str, trigger_type: str = "manual"
    ) -> int:
        with self.db.get_cursor() as cur:
            cur.execute(
                """
                INSERT INTO sync_run (athlete_id, source, trigger_type, status, started_at)
                VALUES (%s, %s, %s, 'running', NOW())
                RETURNING id;
            """,
                (athlete_id, source, trigger_type),
            )
            return cur.fetchone()["id"]

    def finish_sync_run(
        self,
        run_id: int,
        status: str = "completed",
        cursor: Optional[str] = None,
        rows_new: int = 0,
        rows_updated: int = 0,
        rows_rejected: int = 0,
        error_message: Optional[str] = None,
    ) -> None:
        with self.db.get_cursor() as cur:
            cur.execute(
                """
                UPDATE sync_run
                SET finished_at = NOW(),
                    status = %s,
                    cursor = %s,
                    rows_new = %s,
                    rows_updated = %s,
                    rows_rejected = %s,
                    error_message = %s
                WHERE id = %s;
            """,
                (
                    status,
                    cursor,
                    rows_new,
                    rows_updated,
                    rows_rejected,
                    error_message,
                    run_id,
                ),
            )

    def get_last_successful_sync(
        self, athlete_id: str, source: str
    ) -> Optional[Dict[str, Any]]:
        with self.db.get_cursor() as cur:
            cur.execute(
                """
                SELECT * FROM sync_run
                WHERE athlete_id = %s AND source = %s AND status = 'completed'
                ORDER BY finished_at DESC
                LIMIT 1;
            """,
                (athlete_id, source),
            )
            row = cur.fetchone()
            return dict(row) if row else None


class WorkoutRepository:
    def __init__(self, db: Optional[Database] = None):
        self.db = db or get_db()

    def upsert_workouts(
        self, athlete_id: str, source: str, workouts: List[Dict[str, Any]]
    ) -> Tuple[int, int]:
        """
        Idempotently inserts or updates canonical workouts for an athlete.
        Returns (new_count, updated_count).
        """
        if not workouts:
            return 0, 0

        query = """
            INSERT INTO workout (
                athlete_id, source, external_id, workout_type, start_time, end_time,
                utc_offset_min, duration_min, distance_meters, active_kcal,
                avg_heart_rate_bpm, avg_power_watts, avg_cadence_spm, elevation_gain_m,
                ground_contact_time_ms, vertical_oscillation_cm, stride_length_m,
                hr_recovery_1min_bpm, effort_score_estimated, effort_score_user,
                notes, updated_at
            ) VALUES (
                %(athlete_id)s, %(source)s, %(external_id)s, %(workout_type)s, %(start_time)s, %(end_time)s,
                %(utc_offset_min)s, %(duration_min)s, %(distance_meters)s, %(active_kcal)s,
                %(avg_heart_rate_bpm)s, %(avg_power_watts)s, %(avg_cadence_spm)s, %(elevation_gain_m)s,
                %(ground_contact_time_ms)s, %(vertical_oscillation_cm)s, %(stride_length_m)s,
                %(hr_recovery_1min_bpm)s, %(effort_score_estimated)s, %(effort_score_user)s,
                %(notes)s, NOW()
            )
            ON CONFLICT (athlete_id, source, external_id) DO UPDATE SET
                workout_type = EXCLUDED.workout_type,
                start_time = EXCLUDED.start_time,
                end_time = EXCLUDED.end_time,
                utc_offset_min = COALESCE(EXCLUDED.utc_offset_min, workout.utc_offset_min),
                duration_min = EXCLUDED.duration_min,
                distance_meters = COALESCE(EXCLUDED.distance_meters, workout.distance_meters),
                active_kcal = COALESCE(EXCLUDED.active_kcal, workout.active_kcal),
                avg_heart_rate_bpm = COALESCE(EXCLUDED.avg_heart_rate_bpm, workout.avg_heart_rate_bpm),
                avg_power_watts = COALESCE(EXCLUDED.avg_power_watts, workout.avg_power_watts),
                avg_cadence_spm = COALESCE(EXCLUDED.avg_cadence_spm, workout.avg_cadence_spm),
                elevation_gain_m = COALESCE(EXCLUDED.elevation_gain_m, workout.elevation_gain_m),
                ground_contact_time_ms = COALESCE(EXCLUDED.ground_contact_time_ms, workout.ground_contact_time_ms),
                vertical_oscillation_cm = COALESCE(EXCLUDED.vertical_oscillation_cm, workout.vertical_oscillation_cm),
                stride_length_m = COALESCE(EXCLUDED.stride_length_m, workout.stride_length_m),
                hr_recovery_1min_bpm = COALESCE(EXCLUDED.hr_recovery_1min_bpm, workout.hr_recovery_1min_bpm),
                effort_score_estimated = COALESCE(EXCLUDED.effort_score_estimated, workout.effort_score_estimated),
                effort_score_user = COALESCE(EXCLUDED.effort_score_user, workout.effort_score_user),
                notes = COALESCE(EXCLUDED.notes, workout.notes),
                updated_at = NOW()
            RETURNING (xmax = 0) AS is_new;
        """
        new_count = 0
        updated_count = 0
        with self.db.get_cursor() as cur:
            for w in workouts:
                params = {
                    "athlete_id": athlete_id,
                    "source": source,
                    "external_id": str(w["external_id"]),
                    "workout_type": w.get("workout_type", "other"),
                    "start_time": w["start_time"],
                    "end_time": w["end_time"],
                    "utc_offset_min": w.get("utc_offset_min"),
                    "duration_min": float(w.get("duration_min") or 0.0),
                    "distance_meters": float(w.get("distance_meters"))
                    if w.get("distance_meters") is not None
                    else None,
                    "active_kcal": float(w.get("active_kcal"))
                    if w.get("active_kcal") is not None
                    else None,
                    "avg_heart_rate_bpm": float(w.get("avg_heart_rate_bpm"))
                    if w.get("avg_heart_rate_bpm") is not None
                    else None,
                    "avg_power_watts": float(w.get("avg_power_watts"))
                    if w.get("avg_power_watts") is not None
                    else None,
                    "avg_cadence_spm": float(w.get("avg_cadence_spm"))
                    if w.get("avg_cadence_spm") is not None
                    else None,
                    "elevation_gain_m": float(w.get("elevation_gain_m"))
                    if w.get("elevation_gain_m") is not None
                    else None,
                    "ground_contact_time_ms": float(w.get("ground_contact_time_ms"))
                    if w.get("ground_contact_time_ms") is not None
                    else None,
                    "vertical_oscillation_cm": float(w.get("vertical_oscillation_cm"))
                    if w.get("vertical_oscillation_cm") is not None
                    else None,
                    "stride_length_m": float(w.get("stride_length_m"))
                    if w.get("stride_length_m") is not None
                    else None,
                    "hr_recovery_1min_bpm": float(w.get("hr_recovery_1min_bpm"))
                    if w.get("hr_recovery_1min_bpm") is not None
                    else None,
                    "effort_score_estimated": float(w["effort_score_estimated"])
                    if w.get("effort_score_estimated") is not None
                    else None,
                    "effort_score_user": float(w["effort_score_user"])
                    if w.get("effort_score_user") is not None
                    else None,
                    "notes": w.get("notes"),
                }
                cur.execute(query, params)
                res = cur.fetchone()
                if res and res["is_new"]:
                    new_count += 1
                else:
                    updated_count += 1
        return new_count, updated_count

    def get_recent_workouts(
        self,
        athlete_id: str,
        workout_type: Optional[str] = None,
        days: int = 28,
    ) -> List[Dict[str, Any]]:
        conditions = ["athlete_id = %s", "start_time >= NOW() - INTERVAL '%s days'"]
        params = [athlete_id, days]
        if workout_type:
            conditions.append("LOWER(workout_type) = LOWER(%s)")
            params.append(workout_type)

        query = f"""
            SELECT * FROM workout
            WHERE {" AND ".join(conditions)}
            ORDER BY start_time DESC;
        """
        with self.db.get_cursor() as cur:
            cur.execute(query, params)
            return [dict(r) for r in cur.fetchall()]


class LiftSetRepository:
    def __init__(self, db: Optional[Database] = None):
        self.db = db or get_db()

    def upsert_lift_sets(
        self, athlete_id: str, source: str, sets: List[Dict[str, Any]]
    ) -> Tuple[int, int]:
        if not sets:
            return 0, 0

        with self.db.get_cursor() as cur:
            return self._upsert_lift_sets(cur, athlete_id, source, sets)

    def replace_workout_sets(
        self,
        athlete_id: str,
        source: str,
        workout_external_id: str,
        sets: List[Dict[str, Any]],
    ) -> Tuple[int, int]:
        """Atomically replace one source workout, including legacy IDs and deleted sets."""
        if any(
            str(s.get("workout_external_id")) != str(workout_external_id) for s in sets
        ):
            raise ValueError("Replacement contains sets from another workout")
        incoming = {str(s["external_id"]) for s in sets}
        if len(incoming) != len(sets):
            raise ValueError("Replacement contains duplicate set identities")
        with self.db.get_cursor() as cur:
            cur.execute(
                """
                SELECT external_id FROM lift_set
                WHERE athlete_id = %s AND source = %s AND workout_external_id = %s;
            """,
                (athlete_id, source, workout_external_id),
            )
            existing = {r["external_id"] for r in cur.fetchall()}
            cur.execute(
                """
                DELETE FROM lift_set
                WHERE athlete_id = %s AND source = %s AND workout_external_id = %s;
            """,
                (athlete_id, source, workout_external_id),
            )
            self._upsert_lift_sets(cur, athlete_id, source, sets)
        return len(incoming - existing), len(incoming & existing)

    @staticmethod
    def _upsert_lift_sets(
        cur, athlete_id: str, source: str, sets: List[Dict[str, Any]]
    ) -> Tuple[int, int]:
        query = """
            INSERT INTO lift_set (
                athlete_id, source, external_id, workout_external_id, exercise_id,
                exercise_title, weight_kg, reps, rpe, set_type, set_order, performed_at
            ) VALUES (
                %(athlete_id)s, %(source)s, %(external_id)s, %(workout_external_id)s, %(exercise_id)s,
                %(exercise_title)s, %(weight_kg)s, %(reps)s, %(rpe)s, %(set_type)s, %(set_order)s, %(performed_at)s
            )
            ON CONFLICT (athlete_id, source, external_id) DO UPDATE SET
                exercise_id = EXCLUDED.exercise_id,
                exercise_title = EXCLUDED.exercise_title,
                weight_kg = EXCLUDED.weight_kg,
                reps = EXCLUDED.reps,
                rpe = EXCLUDED.rpe,
                set_type = EXCLUDED.set_type,
                set_order = EXCLUDED.set_order,
                performed_at = EXCLUDED.performed_at
            RETURNING (xmax = 0) AS is_new;
        """
        new_count = 0
        updated_count = 0
        for s in sets:
            params = {
                "athlete_id": athlete_id,
                "source": source,
                "external_id": str(s["external_id"]),
                "workout_external_id": str(s.get("workout_external_id") or ""),
                "exercise_id": s["exercise_id"],
                "exercise_title": s.get("exercise_title", s["exercise_id"]),
                "weight_kg": float(s["weight_kg"])
                if s.get("weight_kg") is not None
                else None,
                "reps": int(s["reps"]) if s.get("reps") is not None else None,
                "rpe": float(s["rpe"]) if s.get("rpe") is not None else None,
                "set_type": s.get("set_type", "normal"),
                "set_order": int(s.get("set_order") or 1),
                "performed_at": s["performed_at"],
            }
            cur.execute(query, params)
            res = cur.fetchone()
            if res and res["is_new"]:
                new_count += 1
            else:
                updated_count += 1
        return new_count, updated_count


class DailyMetricsRepository:
    def __init__(self, db: Optional[Database] = None):
        self.db = db or get_db()

    def upsert_daily_metrics(
        self, athlete_id: str, metrics: List[Dict[str, Any]]
    ) -> int:
        if not metrics:
            return 0

        query = """
            INSERT INTO daily_metrics (
                athlete_id, date, step_count, active_energy_kcal, resting_hr_bpm,
                hrv_sdnn_ms, vo2_max, walking_asymmetry_pct, wrist_temp_f,
                sleeping_resp_rate_bpm, oxygen_saturation_pct, walking_hr_bpm,
                weight_kg, sleep_hours, sleep_deep_hours, sleep_rem_hours,
                sleep_efficiency_pct, sleep_start_time, sleep_end_time, updated_at
            ) VALUES (
                %(athlete_id)s, %(date)s, %(step_count)s, %(active_energy_kcal)s, %(resting_hr_bpm)s,
                %(hrv_sdnn_ms)s, %(vo2_max)s, %(walking_asymmetry_pct)s, %(wrist_temp_f)s,
                %(sleeping_resp_rate_bpm)s, %(oxygen_saturation_pct)s, %(walking_hr_bpm)s,
                %(weight_kg)s, %(sleep_hours)s, %(sleep_deep_hours)s, %(sleep_rem_hours)s,
                %(sleep_efficiency_pct)s, %(sleep_start_time)s, %(sleep_end_time)s, NOW()
            )
            ON CONFLICT (athlete_id, date) DO UPDATE SET
                step_count = COALESCE(EXCLUDED.step_count, daily_metrics.step_count),
                active_energy_kcal = COALESCE(EXCLUDED.active_energy_kcal, daily_metrics.active_energy_kcal),
                resting_hr_bpm = COALESCE(EXCLUDED.resting_hr_bpm, daily_metrics.resting_hr_bpm),
                hrv_sdnn_ms = COALESCE(EXCLUDED.hrv_sdnn_ms, daily_metrics.hrv_sdnn_ms),
                vo2_max = COALESCE(EXCLUDED.vo2_max, daily_metrics.vo2_max),
                walking_asymmetry_pct = COALESCE(EXCLUDED.walking_asymmetry_pct, daily_metrics.walking_asymmetry_pct),
                wrist_temp_f = COALESCE(EXCLUDED.wrist_temp_f, daily_metrics.wrist_temp_f),
                sleeping_resp_rate_bpm = COALESCE(EXCLUDED.sleeping_resp_rate_bpm, daily_metrics.sleeping_resp_rate_bpm),
                oxygen_saturation_pct = COALESCE(EXCLUDED.oxygen_saturation_pct, daily_metrics.oxygen_saturation_pct),
                walking_hr_bpm = COALESCE(EXCLUDED.walking_hr_bpm, daily_metrics.walking_hr_bpm),
                weight_kg = COALESCE(EXCLUDED.weight_kg, daily_metrics.weight_kg),
                sleep_hours = COALESCE(EXCLUDED.sleep_hours, daily_metrics.sleep_hours),
                sleep_deep_hours = COALESCE(EXCLUDED.sleep_deep_hours, daily_metrics.sleep_deep_hours),
                sleep_rem_hours = COALESCE(EXCLUDED.sleep_rem_hours, daily_metrics.sleep_rem_hours),
                sleep_efficiency_pct = COALESCE(EXCLUDED.sleep_efficiency_pct, daily_metrics.sleep_efficiency_pct),
                sleep_start_time = COALESCE(EXCLUDED.sleep_start_time, daily_metrics.sleep_start_time),
                sleep_end_time = COALESCE(EXCLUDED.sleep_end_time, daily_metrics.sleep_end_time),
                updated_at = NOW();
        """
        with self.db.get_cursor() as cur:
            for m in metrics:
                params = {
                    "athlete_id": athlete_id,
                    "date": m["date"],
                    "step_count": m.get("step_count"),
                    "active_energy_kcal": m.get("active_energy_kcal"),
                    "resting_hr_bpm": m.get("resting_hr_bpm"),
                    "hrv_sdnn_ms": m.get("hrv_sdnn_ms"),
                    "vo2_max": m.get("vo2_max"),
                    "walking_asymmetry_pct": m.get("walking_asymmetry_pct"),
                    "wrist_temp_f": m.get("wrist_temp_f"),
                    "sleeping_resp_rate_bpm": m.get("sleeping_resp_rate_bpm"),
                    "oxygen_saturation_pct": m.get("oxygen_saturation_pct"),
                    "walking_hr_bpm": m.get("walking_hr_bpm"),
                    "weight_kg": m.get("weight_kg"),
                    "sleep_hours": m.get("sleep_hours"),
                    "sleep_deep_hours": m.get("sleep_deep_hours"),
                    "sleep_rem_hours": m.get("sleep_rem_hours"),
                    "sleep_efficiency_pct": m.get("sleep_efficiency_pct"),
                    "sleep_start_time": m.get("sleep_start_time"),
                    "sleep_end_time": m.get("sleep_end_time"),
                }
                cur.execute(query, params)
        return len(metrics)

    def get_recent_metrics(
        self, athlete_id: str, days: int = 14
    ) -> List[Dict[str, Any]]:
        query = """
            SELECT * FROM daily_metrics
            WHERE athlete_id = %s AND date >= CURRENT_DATE - %s
            ORDER BY date DESC;
        """
        with self.db.get_cursor() as cur:
            cur.execute(query, (athlete_id, days))
            return [dict(r) for r in cur.fetchall()]
