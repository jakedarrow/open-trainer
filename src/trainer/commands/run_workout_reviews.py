"""Run one cloud review tick; diagnostics contain counts/status only."""

import argparse
from datetime import datetime, timezone
import json
import logging
import os

from trainer import migrate, settings
from trainer.db import Database
from trainer import job_heartbeat
from trainer.post_workout_review import (
    APP_SCOPE,
    DiscordAPI,
    ReviewStore,
    STATE_KEY,
    new_state,
    tick,
)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--initialize", action="store_true")
    args = parser.parse_args()
    logging.disable(logging.CRITICAL)
    try:
        cfg = settings.load()
        athlete = cfg["athlete"]["id"]
    except settings.SettingsError as exc:
        print(json.dumps({"status": "missing_configuration", "error": str(exc)}))
        return 1
    discord_cfg = cfg.get("discord", {})
    coach_channel = discord_cfg.get("coach_channel_id") or os.environ.get(
        "DISCORD_CHANNEL_ID"
    )
    athlete_user = discord_cfg.get("athlete_user_id") or os.environ.get(
        "DISCORD_ATHLETE_USER_ID"
    )
    missing = [
        k for k in ("DATABASE_URL", "DISCORD_BOT_TOKEN") if not os.environ.get(k)
    ]
    if not coach_channel:
        missing.append("DISCORD_CHANNEL_ID")
    if not athlete_user:
        missing.append("DISCORD_ATHLETE_USER_ID")
    if missing:
        print(json.dumps({"status": "missing_configuration", "keys": missing}))
        return 1
    db = Database(os.environ["DATABASE_URL"])
    started = datetime.now(timezone.utc)
    # Only real runs record a heartbeat: not previews, setup or a run that
    # found another one holding the lock.
    real_run = not (args.dry_run or args.initialize)
    try:
        migrate.check(db)
        # Transaction lock is pooler-safe; separate writes commit durable delivery claims.
        with db.get_cursor() as lock:
            lock.execute(
                "SELECT pg_try_advisory_xact_lock(hashtext(%s)) AS acquired",
                ("trainer:reviews:" + athlete,),
            )
            if not lock.fetchone()["acquired"]:
                print(json.dumps({"status": "already_running"}))
                return 0
            store = ReviewStore(db, athlete)
            api = DiscordAPI(
                os.environ["DISCORD_BOT_TOKEN"],
                coach_channel,
                athlete_user,
            )
            if args.initialize:
                existing = store.load().get(STATE_KEY)
                if existing and existing.get("channel_id") != APP_SCOPE:
                    raise ValueError("already_initialized")
                api.check()
                latest = api.request(
                    "GET", f"/channels/{api.channel}/messages", params={"limit": 1}
                )
                cursor = latest[0]["id"] if latest else "0"
                if existing:
                    existing.update(
                        user_id=str(api.user),
                        channel_id=str(api.channel),
                        cursor=cursor,
                    )
                store.save(
                    existing
                    or new_state(
                        datetime.now(timezone.utc), api.user, api.channel, cursor
                    )
                )
                print(
                    json.dumps(
                        {"status": "initialized", "historical_workouts_excluded": True}
                    )
                )
                return 0
            # Dry runs never import, persist, or send messages.
            if not args.dry_run and os.environ.get("HEVY_API_KEY"):
                with db.get_cursor() as ingest_lock:
                    ingest_lock.execute(
                        "SELECT pg_try_advisory_xact_lock(hashtext(%s)) AS acquired",
                        ("trainer:ingestion:" + athlete,),
                    )
                    if ingest_lock.fetchone()["acquired"]:
                        from trainer.sync_service import SyncService

                        result = SyncService(db).sync_hevy(
                            athlete, trigger_type="workout_review"
                        )
                        if result.get("status") != "completed":
                            # Apple Health reviews/replies should still work when Hevy is unavailable.
                            print(json.dumps({"hevy_refresh": "failed"}))
            # Source alerts are independent of workout check-ins; either can fail without
            # preventing the other from being attempted. Same existing singleton lock.
            try:
                result = tick(store, api, dry_run=args.dry_run)
            except Exception as exc:  # noqa: BLE001 - one sub-job's failure must not stop the others
                result = {"status": "failed", "error_type": type(exc).__name__}
            try:
                from trainer.sync_alerts import AlertStore, tick as alert_tick

                alerts = alert_tick(AlertStore(db, athlete), api, dry_run=args.dry_run)
                # Preview output stays counts/status-only in cloud logs.
                result["sync_alerts"] = {
                    k: v
                    for k, v in alerts.items()
                    if k in ("status", "sent", "recovery_edits", "uncertain")
                }
            except Exception as exc:  # noqa: BLE001 - one sub-job's failure must not stop the others
                result["sync_alerts"] = {
                    "status": "failed",
                    "error_type": type(exc).__name__,
                }
            try:
                # Daily weigh-in prompt; disabled unless BODYWEIGHT_PROMPT_ENABLED=true (docs/BODYWEIGHT.md).
                from trainer.bodyweight import (
                    BodyweightStore,
                    config as weight_config,
                    tick as weight_tick,
                )

                result["bodyweight"] = weight_tick(
                    BodyweightStore(db, athlete),
                    api,
                    weight_config(),
                    dry_run=args.dry_run,
                )
            except Exception as exc:  # noqa: BLE001 - one sub-job's failure must not stop the others
                result["bodyweight"] = {
                    "status": "failed",
                    "error_type": type(exc).__name__,
                }
            try:
                # Evening food-log reminder in #nutrition; disabled unless
                # FOOD_LOG_REMINDER_ENABLED=true, skipped without
                # NUTRITION_CHANNEL_ID (docs/BODYWEIGHT.md).
                from trainer.food_log_reminder import (
                    ReminderStore,
                    config as reminder_config,
                    tick as reminder_tick,
                )

                reminder_cfg = reminder_config()
                nutrition_api = (
                    DiscordAPI(
                        os.environ["DISCORD_BOT_TOKEN"],
                        reminder_cfg["channel_id"],
                        athlete_user,
                    )
                    if reminder_cfg["channel_id"]
                    else None
                )
                result["food_log_reminder"] = reminder_tick(
                    ReminderStore(db, athlete),
                    nutrition_api,
                    reminder_cfg,
                    dry_run=args.dry_run,
                )
            except Exception as exc:  # noqa: BLE001 - one sub-job's failure must not stop the others
                result["food_log_reminder"] = {
                    "status": "failed",
                    "error_type": type(exc).__name__,
                }
            code = (
                0
                if (
                    result["status"] in ("completed", "dry_run")
                    and result["sync_alerts"]["status"]
                    in ("completed", "dry_run", "disabled")
                    and result["bodyweight"]["status"]
                    in ("completed", "dry_run", "disabled", "not_initialized")
                    and result["food_log_reminder"]["status"]
                    in (
                        "completed",
                        "dry_run",
                        "disabled",
                        "skipped",
                        "not_initialized",
                    )
                )
                else 1
            )
            if real_run:
                result["heartbeat"] = job_heartbeat.record(
                    db, "checkins", started, code == 0, athlete
                )
            try:
                # After recording, so this run counts. A failure here is reported
                # but doesn't fail the job or change the heartbeat above.
                result["pi_fallback"] = job_heartbeat.failover_tick(
                    db, api, athlete, dry_run=args.dry_run
                )
            except Exception as exc:  # noqa: BLE001 - one sub-job's failure must not stop the others
                result["pi_fallback"] = {
                    "status": "failed",
                    "error_type": type(exc).__name__,
                }
            print(json.dumps(result))
            return code
    except migrate.SchemaError as exc:
        print(json.dumps({"status": "database_mismatch", "error": str(exc)}))
        return 1
    except Exception as exc:  # noqa: BLE001 - top-level job handler records the failed heartbeat
        if real_run:
            job_heartbeat.record(db, "checkins", started, False, athlete)
        print(json.dumps({"status": "failed", "error_type": type(exc).__name__}))
        return 1
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())
