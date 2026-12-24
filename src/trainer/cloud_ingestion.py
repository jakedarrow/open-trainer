"""Unattended ingestion only: Hevy + direct Apple Health check -> PostgreSQL."""

import csv
from datetime import date, datetime, timedelta, timezone
import json
import logging
import math
import os
from pathlib import Path
from zoneinfo import ZoneInfo
from trainer.activity_rings import RING_COLUMNS
from trainer import settings


class ExportError(ValueError):
    pass


def validate_exports(staging, now=None):
    """Reject dropped rows, invalid values and freshly uploaded but stale exports."""
    now = now or datetime.now(timezone.utc)
    today = now.astimezone(ZoneInfo("America/Los_Angeles")).date()
    dates = []
    fresh_metric_day = False
    numeric_fields = {
        "duration_min",
        "distance_miles",
        "active_kcal",
        "avg_heart_rate_bpm",
        "avg_power_watts",
        "avg_cadence_spm",
        "ground_contact_time_ms",
        "vertical_oscillation_cm",
        "stride_length_m",
        "elevation_gain_ft",
        "hr_recovery_1min_bpm",
        "duration_hours",
        "step_count",
        "active_energy_kcal",
        "resting_hr_bpm",
        "hrv_sdnn_ms",
        "vo2_max",
        "walking_hr_bpm",
        "wrist_temp_f",
        "sleeping_resp_rate_bpm",
        "walking_asymmetry_pct",
        "oxygen_saturation_pct",
        "body_mass_kg",
    }
    numeric_fields.update(RING_COLUMNS)
    for name, required in (
        (
            "daily_workouts.csv",
            {"workout_id", "workout_type", "start_date", "duration_min"},
        ),
        ("daily_sleep_raw.csv", {"start_date", "end_date", "duration_hours", "stage"}),
        ("daily_metrics.csv", {"date"}),
    ):
        seen = set()
        with (Path(staging) / name).open(encoding="utf-8-sig", newline="") as stream:
            reader = csv.DictReader(stream, strict=True)
            if not required <= set(reader.fieldnames or []):
                raise ExportError(f"Invalid headers: {name}")
            for row in reader:
                if None in row or any(row.get(key) in (None, "") for key in required):
                    raise ExportError(f"Incomplete row: {name}, line {reader.line_num}")
                try:
                    row_today = today
                    if name == "daily_metrics.csv" and row.get("time_zone"):
                        row_today = now.astimezone(ZoneInfo(row["time_zone"])).date()
                    for key, value in row.items():
                        if not value:
                            continue
                        if key in ("start_date", "end_date"):
                            parsed = datetime.fromisoformat(
                                value.replace("Z", "+00:00")
                            )
                            if parsed.tzinfo is None:
                                raise ValueError("Missing UTC offset")
                        elif key == "date":
                            metric_day = date.fromisoformat(value)
                            if metric_day > row_today:
                                raise ValueError("Future metric date")
                            dates.append(metric_day)
                            fresh_metric_day = (
                                fresh_metric_day
                                or metric_day >= row_today - timedelta(days=1)
                            )
                        elif key in numeric_fields:
                            if not math.isfinite(float(value)):
                                raise ValueError("Non-finite value")
                            if key in RING_COLUMNS and float(value) < 0:
                                raise ValueError("Negative Activity summary")
                            if key == "ring_paused" and float(value) not in (0, 1):
                                raise ValueError("Invalid Activity pause state")
                    identity = (
                        row.get("workout_id") or row.get("date") or row.get("record_id")
                    )
                    if identity and identity in seen:
                        raise ValueError("Duplicate record")
                    seen.add(identity)
                except (ValueError, TypeError, KeyError):
                    raise ExportError(
                        f"Invalid value: {name}, line {reader.line_num}"
                    ) from None
    if not dates or not fresh_metric_day:
        raise ExportError(
            "Daily metrics must cover yesterday or today, with no future dates"
        )


def _transport():
    raw = os.environ.get("APPLE_HEALTH_TRANSPORT")
    if raw:
        return raw.strip().lower()
    try:
        return (settings.get("health", "transport") or "direct").strip().lower()
    except settings.SettingsError:
        return "direct"


def run_ingestion(service, athlete=None, trigger="cloud"):
    """Attempt each pull source; stale direct phone uploads are informational.

    In direct transport mode, Apple Health is pushed by the phone and freshness
    alerts are owned by sync_alerts_v1. Reporting stale phone uploads as a job
    failure would fail the runner's heartbeat and trigger false failover alerts
    even when the runner is healthy and Hevy synced cleanly.
    """
    athlete = athlete or settings.athlete_id()
    transport = _transport()
    if transport == "direct":
        # The phone imports on arrival; scheduled runs only report its freshness.
        with service.db.get_cursor() as cur:
            cur.execute(
                "SELECT max(generated_at) AS latest FROM health_upload_receipt WHERE athlete_id=%s",
                (athlete,),
            )
            latest = cur.fetchone()["latest"]
        apple = {
            "status": "completed"
            if latest and latest >= datetime.now(timezone.utc) - timedelta(hours=48)
            else "stale"
        }
    else:
        raise ExportError(f"Unsupported Apple Health transport: {transport}")
    sources = {
        "apple_health": apple,
        "hevy": service.sync_hevy(athlete, trigger_type=trigger),
    }
    # SyncService retains private diagnostics in PostgreSQL, not runner logs.
    allowed = {
        "status",
        "workouts_new",
        "workouts_updated",
        "metrics_updated",
        "rows_new",
        "rows_updated",
    }
    job_ok = sources["hevy"].get("status") == "completed"
    return {
        "status": "completed" if job_ok else "failed",
        "sources": {
            name: {key: value for key, value in result.items() if key in allowed}
            for name, result in sources.items()
        },
    }


def main():
    logging.disable(logging.CRITICAL)
    required = ("DATABASE_URL", "HEVY_API_KEY")
    missing = [key for key in required if not os.environ.get(key)]
    if missing:
        print(json.dumps({"status": "failed", "missing_configuration": missing}))
        return 1
    from trainer.db import Database
    from trainer.sync_service import SyncService

    from trainer import job_heartbeat, migrate

    try:
        athlete = settings.athlete_id()
    except settings.SettingsError as exc:
        print(json.dumps({"status": "missing_configuration", "error": str(exc)}))
        return 1
    db = Database(os.environ["DATABASE_URL"])
    started = datetime.now(timezone.utc)
    try:
        migrate.check(db)
        service = SyncService(db)
        if not service.athlete_repo.get_athlete(athlete):
            raise ExportError("Configured athlete does not exist")
        # A transaction-scoped lock works with pooled connections and
        # disappears even if the runner is killed. Writes use other pool slots.
        with db.get_cursor() as cur:
            cur.execute(
                "SELECT pg_try_advisory_xact_lock(hashtext(%s)) AS acquired",
                ("trainer:ingestion:" + athlete,),
            )
            if not cur.fetchone()["acquired"]:
                print(
                    json.dumps(
                        {
                            "status": "skipped",
                            "reason": "Another ingestion run is active",
                        }
                    )
                )
                return 0
            result = run_ingestion(service, athlete)
        # Which runner executed this job, for fallback detection. Never raises.
        result["heartbeat"] = job_heartbeat.record(
            db, "ingestion", started, result["status"] == "completed", athlete
        )
        print(json.dumps(result, indent=2))
        return 0 if result["status"] == "completed" else 1
    except migrate.SchemaError as exc:
        print(json.dumps({"status": "database_mismatch", "error": str(exc)}))
        return 1
    except Exception as exc:  # noqa: BLE001 - top-level job handler records the failed heartbeat
        job_heartbeat.record(db, "ingestion", started, False, athlete)
        print(json.dumps({"status": "failed", "error_type": type(exc).__name__}))
        return 1
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())
