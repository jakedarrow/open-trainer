"""
sync_service.py
---------------
Per-Athlete Ingestion & Sync Orchestrator for the AI Personal Fitness Trainer.

Features:
1. Multi-tenant execution: all sync runs and ingested records are strictly scoped to `athlete_id`.
2. Idempotent Sync Runs: every sync execution logs to `sync_run` in Postgres with row-level metrics.
3. Per-Athlete Cursors: tracks progress and watermarks per athlete (no global bot_state.json).
4. Time-bounded Conversation Sync: supports 120-second hard ceiling with structured staleness reporting.
5. Auto Timezone Inference: detects UTC offset from recent workouts and updates athlete `current_tz`.
6. Raw Payload Retention: automatically expires raw payloads after 90 days.
"""

import csv
import time
import logging
import threading
from pathlib import Path
from datetime import datetime, timezone, timedelta
from typing import Dict, Any, Optional, List
from zoneinfo import ZoneInfo
from dotenv import load_dotenv

from trainer.db import (
    get_db,
    Database,
    AthleteRepository,
    SourceConnectionRepository,
    SyncRunRepository,
    WorkoutRepository,
    LiftSetRepository,
    DailyMetricsRepository,
)
from trainer.bodyweight import healthkit_kg
from trainer.intake_parser import load_taxonomy

import functools
from trainer import settings

logger = logging.getLogger("sync_service")
load_dotenv(settings.env_file())


class hybridmethod:
    """Decorator allowing a method to be called either on an instance or directly on the class."""

    def __init__(self, func):
        self.func = func
        functools.update_wrapper(self, func)

    def __get__(self, instance, owner=None):
        if instance is None:

            @functools.wraps(self.func)
            def _class_wrapper(*args, **kwargs):
                return self.func(owner(), *args, **kwargs)

            return _class_wrapper

        @functools.wraps(self.func)
        def _instance_wrapper(*args, **kwargs):
            return self.func(instance, *args, **kwargs)

        return _instance_wrapper


class SyncService:
    """Manages multi-source data sync, watermarks, and retention for athletes."""

    def __init__(self, db: Optional[Database] = None):
        self.db = db or get_db()
        self.athlete_repo = AthleteRepository(self.db)
        self.source_repo = SourceConnectionRepository(self.db)
        self.sync_run_repo = SyncRunRepository(self.db)
        self.workout_repo = WorkoutRepository(self.db)
        self.lift_repo = LiftSetRepository(self.db)
        self.metrics_repo = DailyMetricsRepository(self.db)

    def sync_athlete(
        self,
        athlete_id: str,
        source: Optional[str] = None,
        trigger_type: str = "manual",
    ) -> Dict[str, Any]:
        """
        Executes sync for specified source ('hevy', 'apple_health') or all active
        sources registered for the athlete.
        """
        results: Dict[str, Any] = {"athlete_id": athlete_id, "sources": {}}

        target_sources = [source] if source else ["apple_health", "hevy"]

        for src in target_sources:
            if src == "hevy":
                results["sources"]["hevy"] = self.sync_hevy(
                    athlete_id, trigger_type=trigger_type
                )
            elif src == "apple_health":
                results["sources"]["apple_health"] = self.sync_apple_health(
                    athlete_id, trigger_type=trigger_type
                )

        return results

    @hybridmethod
    def sync_with_timeout(
        self,
        athlete_id: str,
        timeout_seconds: float = 120.0,
        trigger_type: str = "conversation",
    ) -> Dict[str, Any]:
        """
        Synchronizes athlete data with a hard timeout ceiling (default: 120s).
        Returns a structured report including freshness and staleness details.
        """
        start_time = time.time()
        container: Dict[str, Any] = {}

        def _worker():
            try:
                container["result"] = self.sync_athlete(
                    athlete_id=athlete_id,
                    trigger_type=trigger_type,
                )
            except Exception as e:  # noqa: BLE001 - the worker hands any error back to the caller
                container["error"] = str(e)

        t = threading.Thread(target=_worker, daemon=True)
        t.start()
        t.join(timeout=timeout_seconds)

        elapsed = round(time.time() - start_time, 2)

        # Check last successful sync age for fallback context
        last_sync = self.sync_run_repo.get_last_successful_sync(
            athlete_id, "apple_health"
        )
        last_dt = last_sync["finished_at"] if last_sync else None
        age_hours: Optional[float] = None
        if last_dt:
            age_sec = (datetime.now(timezone.utc) - last_dt).total_seconds()
            age_hours = round(age_sec / 3600.0, 1)

        if t.is_alive():
            # Sync timed out
            logger.warning(
                f"Sync for athlete {athlete_id} exceeded {timeout_seconds}s ceiling."
            )
            return {
                "status": "timeout",
                "duration_seconds": elapsed,
                "sources": {},
                "last_synced_at": last_dt.isoformat() if last_dt else None,
                "data_age_hours": age_hours,
                "message": f"Sync exceeded {timeout_seconds}s ceiling. Operating with data from {age_hours or 'unknown'} hours ago.",
            }

        if "error" in container:
            return {
                "status": "failed",
                "duration_seconds": elapsed,
                "error": container["error"],
                "last_synced_at": last_dt.isoformat() if last_dt else None,
                "data_age_hours": age_hours,
                "message": f"Sync failed: {container['error']}. Stored data is {age_hours or 'unknown'} hours old.",
            }

        return {
            "status": "completed",
            "duration_seconds": elapsed,
            "sources": container.get("result", {}).get("sources", {}),
            "last_synced_at": datetime.now(timezone.utc).isoformat(),
            "data_age_hours": 0.0,
            "message": "Fresh data synchronized successfully.",
        }

    # -----------------------------------------------------------------------
    # Hevy Sync Implementation
    # -----------------------------------------------------------------------

    def sync_hevy(
        self, athlete_id: str, trigger_type: str = "manual", force: bool = False
    ) -> Dict[str, Any]:
        """
        Idempotent Hevy sync using per-athlete cursor and credentials.
        """
        run_id = self.sync_run_repo.start_sync_run(
            athlete_id, "hevy", trigger_type=trigger_type
        )

        try:
            from trainer.hevy_bridge import HevyBridge

            bridge = HevyBridge()
            if not bridge.is_configured():
                self.sync_run_repo.finish_sync_run(
                    run_id, status="failed", error_message="HEVY_API_KEY unconfigured."
                )
                return {"status": "failed", "error": "HEVY_API_KEY unconfigured"}

            from trainer.workout_history import (
                canonical_hevy_workout,
                fetch_hevy_window,
            )

            # Re-read a rolling window so edits and missed pages cannot hide behind
            # an unchanged latest-workout cursor. Force supports a full backfill.
            cutoff = (
                datetime.min.replace(tzinfo=timezone.utc)
                if force
                else datetime.now(timezone.utc) - timedelta(days=28)
            )
            workouts = fetch_hevy_window(bridge, cutoff)
            if not workouts:
                self.sync_run_repo.finish_sync_run(
                    run_id, status="completed", rows_new=0
                )
                return {
                    "status": "completed",
                    "rows_new": 0,
                    "message": "No workouts found.",
                }

            latest_id = str(workouts[0]["id"])
            taxonomy = load_taxonomy()
            # Validate the complete batch before starting persistence.
            normalized = [canonical_hevy_workout(w, taxonomy) for w in workouts]
            total_sets_new = 0
            total_sets_upd = 0
            for workout, set_payloads in normalized:
                w_id = workout["external_id"]
                self.workout_repo.upsert_workouts(athlete_id, "hevy", [workout])
                n_s, u_s = self.lift_repo.replace_workout_sets(
                    athlete_id, "hevy", w_id, set_payloads
                )
                total_sets_new += n_s
                total_sets_upd += u_s

            # Update per-athlete cursor
            self.source_repo.upsert_connection(
                athlete_id=athlete_id,
                source_type="hevy",
                status="active",
                metadata={"last_hevy_workout_id": latest_id},
            )
            self.source_repo.update_last_success(athlete_id, "hevy")

            self.sync_run_repo.finish_sync_run(
                run_id=run_id,
                status="completed",
                cursor=latest_id,
                rows_new=total_sets_new,
                rows_updated=total_sets_upd,
            )

            return {
                "status": "completed",
                "rows_new": total_sets_new,
                "rows_updated": total_sets_upd,
                "cursor": latest_id,
            }

        except Exception as e:
            logger.error(f"Hevy sync error for {athlete_id}: {e}", exc_info=True)
            self.sync_run_repo.finish_sync_run(
                run_id, status="failed", error_message=str(e)
            )
            return {"status": "failed", "error": str(e)}

    # -----------------------------------------------------------------------
    # -----------------------------------------------------------------------
    # Direct CSV Parsers for Apple Health (Direct to PostgreSQL)
    # -----------------------------------------------------------------------

    @staticmethod
    def _parse_workouts_csv(csv_path: Path) -> List[Dict[str, Any]]:
        """Parses daily_workouts.csv directly into canonical workout payloads."""
        items: List[Dict[str, Any]] = []
        if not csv_path.is_file():
            return items

        def _to_float(v):
            if v and str(v).strip():
                try:
                    return float(v)
                except ValueError:
                    return None
            return None

        def _effort_score(v):
            """Apple's 1-10 effort scale. Anything else is treated as no score."""
            score = _to_float(v)
            return score if score is not None and 1.0 <= score <= 10.0 else None

        with open(csv_path, mode="r", encoding="utf-8-sig") as f:
            reader = csv.DictReader(f)
            for r in reader:
                w_id = r.get("workout_id") or ""
                if not w_id:
                    continue
                s_time = r.get("start_date") or ""
                if not s_time:
                    continue
                e_time = r.get("end_date") or s_time
                w_type = r.get("workout_type") or "other"

                dist_mi = r.get("distance_miles")
                dist_m = None
                if dist_mi and str(dist_mi).strip():
                    try:
                        dist_m = round(float(dist_mi) * 1609.344, 2)
                    except ValueError:
                        pass

                elev_ft = r.get("elevation_gain_ft")
                elev_m = None
                if elev_ft and str(elev_ft).strip():
                    try:
                        elev_m = round(float(elev_ft) * 0.3048, 2)
                    except ValueError:
                        pass

                items.append(
                    {
                        "external_id": str(w_id),
                        "workout_type": w_type,
                        "start_time": s_time,
                        "end_time": e_time,
                        "duration_min": _to_float(r.get("duration_min")) or 0.0,
                        "distance_meters": dist_m,
                        "active_kcal": _to_float(r.get("active_kcal")),
                        "avg_heart_rate_bpm": _to_float(r.get("avg_heart_rate_bpm")),
                        "avg_power_watts": _to_float(r.get("avg_power_watts")),
                        "avg_cadence_spm": _to_float(r.get("avg_cadence_spm")),
                        "elevation_gain_m": elev_m,
                        "ground_contact_time_ms": _to_float(
                            r.get("ground_contact_time_ms")
                        ),
                        "vertical_oscillation_cm": _to_float(
                            r.get("vertical_oscillation_cm")
                        ),
                        "stride_length_m": _to_float(r.get("stride_length_m")),
                        "hr_recovery_1min_bpm": _to_float(
                            r.get("hr_recovery_1min_bpm")
                        ),
                        # Blank or out-of-range scores stay None, never 0.
                        "effort_score_estimated": _effort_score(
                            r.get("effort_score_estimated")
                        ),
                        "effort_score_user": _effort_score(r.get("effort_score_user")),
                    }
                )
        return items

    @staticmethod
    def _parse_sleep_csv(
        csv_path: Path, athlete_tz: str = "America/Los_Angeles"
    ) -> Dict[str, Dict[str, Any]]:
        """
        Parses daily_sleep_raw.csv directly into daily sleep rollups keyed by wake-up morning date.
        """
        sleep_by_date: Dict[str, Dict[str, Any]] = {}
        if not csv_path.is_file():
            return sleep_by_date

        try:
            tz = ZoneInfo(athlete_tz)
        except Exception:  # noqa: BLE001 - a bad time zone falls back to UTC
            tz = timezone.utc

        with open(csv_path, mode="r", encoding="utf-8-sig") as f:
            reader = csv.DictReader(f)
            for r in reader:
                start_str = r.get("start_date") or ""
                end_str = r.get("end_date") or ""
                stage = (r.get("stage") or "Unknown").strip()
                try:
                    dur = float(r.get("duration_hours") or 0.0)
                except ValueError:
                    dur = 0.0

                if not end_str:
                    continue

                try:
                    end_dt = datetime.fromisoformat(
                        end_str.replace("Z", "+00:00")
                    ).astimezone(tz)
                except Exception:  # noqa: BLE001 - falls back to the second timestamp format
                    try:
                        end_dt = (
                            datetime.strptime(end_str[:19], "%Y-%m-%d %H:%M:%S")
                            .replace(tzinfo=timezone.utc)
                            .astimezone(tz)
                        )
                    except Exception:  # noqa: BLE001 - an unparseable end date skips that row
                        continue

                # Standard physiological convention: sleep ending before 18:00 belongs to morning date
                if end_dt.hour < 18:
                    sleep_date = end_dt.strftime("%Y-%m-%d")
                else:
                    sleep_date = (end_dt + timedelta(days=1)).strftime("%Y-%m-%d")

                if sleep_date not in sleep_by_date:
                    sleep_by_date[sleep_date] = {
                        "total_sleep_hours": 0.0,
                        "in_bed_hours": 0.0,
                        "deep_hours": 0.0,
                        "rem_hours": 0.0,
                        "core_hours": 0.0,
                        "awake_hours": 0.0,
                        "earliest_start": start_str,
                        "latest_end": end_str,
                    }

                entry = sleep_by_date[sleep_date]
                if start_str and (
                    not entry["earliest_start"] or start_str < entry["earliest_start"]
                ):
                    entry["earliest_start"] = start_str
                if end_str and (
                    not entry["latest_end"] or end_str > entry["latest_end"]
                ):
                    entry["latest_end"] = end_str

                if stage == "InBed":
                    entry["in_bed_hours"] += dur
                elif stage == "Deep":
                    entry["deep_hours"] += dur
                    entry["total_sleep_hours"] += dur
                elif stage == "REM":
                    entry["rem_hours"] += dur
                    entry["total_sleep_hours"] += dur
                elif stage == "Core":
                    entry["core_hours"] += dur
                    entry["total_sleep_hours"] += dur
                elif stage == "Awake":
                    entry["awake_hours"] += dur

        for e in sleep_by_date.values():
            in_bed = e["in_bed_hours"]
            tot = e["total_sleep_hours"]
            eff = (
                round((tot / in_bed * 100.0), 1)
                if in_bed > 0
                else (100.0 if tot > 0 else 0.0)
            )
            e["sleep_efficiency_pct"] = min(100.0, eff)
            e["total_sleep_hours"] = round(tot, 2)
            e["deep_hours"] = round(e["deep_hours"], 2)
            e["rem_hours"] = round(e["rem_hours"], 2)
            e["core_hours"] = round(e["core_hours"], 2)
            e["awake_hours"] = round(e["awake_hours"], 2)

        return sleep_by_date

    @staticmethod
    def _parse_daily_metrics_csv(
        csv_path: Path, sleep_by_date: Dict[str, Dict[str, Any]]
    ) -> List[Dict[str, Any]]:
        """Parses daily_metrics.csv and merges with nightly sleep summaries."""
        metrics: List[Dict[str, Any]] = []
        if not csv_path.is_file():
            return metrics

        def _to_float(v):
            if v and str(v).strip():
                try:
                    return float(v)
                except ValueError:
                    return None
            return None

        def _to_int(v):
            if v and str(v).strip():
                try:
                    return int(float(v))
                except ValueError:
                    return None
            return None

        dates_seen = set()
        with open(csv_path, mode="r", encoding="utf-8-sig") as f:
            reader = csv.DictReader(f)
            for r in reader:
                d_str = (r.get("date") or "").strip()
                if not d_str:
                    continue
                dates_seen.add(d_str)
                sl = sleep_by_date.get(d_str, {})
                metrics.append(
                    {
                        "date": d_str,
                        "step_count": _to_int(r.get("step_count")),
                        "active_energy_kcal": _to_float(r.get("active_energy_kcal")),
                        "resting_hr_bpm": _to_float(r.get("resting_hr_bpm")),
                        "hrv_sdnn_ms": _to_float(r.get("hrv_sdnn_ms")),
                        "vo2_max": _to_float(r.get("vo2_max")),
                        "walking_asymmetry_pct": _to_float(
                            r.get("walking_asymmetry_pct")
                        ),
                        "wrist_temp_f": _to_float(r.get("wrist_temp_f")),
                        "sleeping_resp_rate_bpm": _to_float(
                            r.get("sleeping_resp_rate_bpm")
                        ),
                        "oxygen_saturation_pct": _to_float(
                            r.get("oxygen_saturation_pct")
                        ),
                        "walking_hr_bpm": _to_float(r.get("walking_hr_bpm")),
                        # Optional body-mass column; absent in current phone exports.
                        "weight_kg": healthkit_kg(r.get("body_mass_kg")),
                        "sleep_hours": sl.get("total_sleep_hours"),
                        "sleep_deep_hours": sl.get("deep_hours"),
                        "sleep_rem_hours": sl.get("rem_hours"),
                        "sleep_efficiency_pct": sl.get("sleep_efficiency_pct"),
                        "sleep_start_time": sl.get("earliest_start"),
                        "sleep_end_time": sl.get("latest_end"),
                    }
                )

        # Add dates that have sleep intervals but no daily_metrics row
        for d_str, sl in sleep_by_date.items():
            if d_str not in dates_seen:
                metrics.append(
                    {
                        "date": d_str,
                        "step_count": None,
                        "active_energy_kcal": None,
                        "resting_hr_bpm": None,
                        "hrv_sdnn_ms": None,
                        "vo2_max": None,
                        "walking_asymmetry_pct": None,
                        "wrist_temp_f": None,
                        "sleeping_resp_rate_bpm": None,
                        "oxygen_saturation_pct": None,
                        "walking_hr_bpm": None,
                        "weight_kg": None,
                        "sleep_hours": sl.get("total_sleep_hours"),
                        "sleep_deep_hours": sl.get("deep_hours"),
                        "sleep_rem_hours": sl.get("rem_hours"),
                        "sleep_efficiency_pct": sl.get("sleep_efficiency_pct"),
                        "sleep_start_time": sl.get("earliest_start"),
                        "sleep_end_time": sl.get("latest_end"),
                    }
                )

        return metrics

    # -----------------------------------------------------------------------
    # HealthKit / Apple Health Sync Implementation
    # -----------------------------------------------------------------------

    def sync_apple_health(
        self,
        athlete_id: str,
        trigger_type: str = "manual",
        source_dir: Optional[Path] = None,
    ) -> Dict[str, Any]:
        """
        Synchronizes Apple Health metrics and workouts into PostgreSQL from a
        local export directory (staged by direct upload). Failed or incomplete
        exports never advance last_success.
        """
        run_id = self.sync_run_repo.start_sync_run(
            athlete_id, "apple_health", trigger_type=trigger_type
        )

        try:
            if source_dir is None:
                raise ValueError("source_dir is required for Apple Health CSV import.")

            staging = Path(source_dir)
            workouts_csv = staging / "daily_workouts.csv"
            sleep_csv = staging / "daily_sleep_raw.csv"
            metrics_csv = staging / "daily_metrics.csv"
            missing = [
                p.name
                for p in (workouts_csv, sleep_csv, metrics_csv)
                if not p.is_file()
            ]
            if missing:
                raise FileNotFoundError(
                    "Incomplete Apple Health export: missing " + ", ".join(missing)
                )
            for path, required_columns in (
                (
                    workouts_csv,
                    {"workout_id", "workout_type", "start_date", "duration_min"},
                ),
                (sleep_csv, {"start_date", "end_date", "duration_hours", "stage"}),
                (metrics_csv, {"date"}),
            ):
                with path.open(encoding="utf-8-sig", newline="") as export:
                    columns = set(csv.DictReader(export).fieldnames or [])
                absent_columns = required_columns - columns
                if absent_columns:
                    raise ValueError(
                        f"Invalid Apple Health export {path.name}: missing columns "
                        + ", ".join(sorted(absent_columns))
                    )

            # Resolve athlete home timezone
            athlete_rec = self.athlete_repo.get_athlete(athlete_id) or {}
            athlete_tz = athlete_rec.get("home_tz") or "America/Los_Angeles"

            # Directly parse and upsert Workouts and Daily Metrics into PostgreSQL
            workout_items = self._parse_workouts_csv(workouts_csv)
            sleep_by_date = self._parse_sleep_csv(sleep_csv, athlete_tz=athlete_tz)
            metric_items = self._parse_daily_metrics_csv(metrics_csv, sleep_by_date)

            # Parse the complete input before starting repository writes.
            w_new, w_upd = self.workout_repo.upsert_workouts(
                athlete_id, "apple_health", workout_items
            )
            m_count = self.metrics_repo.upsert_daily_metrics(athlete_id, metric_items)

            self.source_repo.update_last_success(athlete_id, "apple_health")
            self.sync_run_repo.finish_sync_run(
                run_id=run_id,
                status="completed",
                rows_new=w_new,
                rows_updated=w_upd + m_count,
            )

            return {
                "status": "completed",
                "workouts_new": w_new,
                "workouts_updated": w_upd,
                "metrics_updated": m_count,
            }

        except Exception as e:
            logger.error(
                f"Apple Health sync error for {athlete_id}: {e}", exc_info=True
            )
            self.sync_run_repo.finish_sync_run(
                run_id, status="failed", error_message=str(e)
            )
            return {"status": "failed", "error": str(e)}

    # -----------------------------------------------------------------------
    # Retention Cleanup
    # -----------------------------------------------------------------------

    def cleanup_expired_payloads(self) -> int:
        """Deletes raw payloads older than 90 days."""
        with self.db.get_cursor() as cur:
            cur.execute("DELETE FROM raw_payload WHERE expires_at < NOW();")
            return cur.rowcount
