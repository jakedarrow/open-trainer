#!/usr/bin/env python3
"""List past plain (non-Reply) Discord messages that map to exactly one open check-in.

Uses the same rule as the live worker (feedback_routing.py): a message counts only
if exactly one check-in was awaiting feedback when it was sent. Ambiguous messages
and general chat are counted, never imported.

Dry run by default: reads PostgreSQL and Discord history, writes nothing. --commit saves
the listed messages as feedback in PostgreSQL. It never sends Discord messages, so no
acknowledgements are posted for historical messages.
"""

import argparse
import copy
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path

from trainer import settings
from trainer.feedback_routing import DISCORD_EPOCH_MS, backfill_candidates
from trainer.post_workout_review import STATE_KEY

UTC = timezone.utc


def snowflake_at(moment):
    return str(max(0, int(moment.timestamp() * 1000) - DISCORD_EPOCH_MS) << 22)


def run(store, api, now, days=14, commit=False):
    root = store.load()
    if not root.get(STATE_KEY):
        return {"status": "not_initialized"}
    state = copy.deepcopy(root[STATE_KEY])
    # Messages after the live cursor belong to the next worker run (which acknowledges them).
    cursor = int(state.get("cursor") or 0)
    messages = [
        m
        for m in api.messages(snowflake_at(now - timedelta(days=days)))
        if int(m["id"]) <= cursor
    ]
    mapped, skipped = backfill_candidates(state, messages, now)
    if commit and mapped:
        store.save(state)
    return {
        "status": "committed" if commit else "dry_run",
        "messages_scanned": len(messages),
        "mapped": mapped,
        "skipped": skipped,
    }


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--env-file", type=Path, default=settings.env_file())
    p.add_argument("--athlete", help="default: athlete.id in the settings")
    p.add_argument("--days", type=int, default=14)
    p.add_argument("--no-text", action="store_true", help="Hide message previews")
    p.add_argument(
        "--commit",
        action="store_true",
        help="Write the listed feedback to PostgreSQL (no Discord sends)",
    )
    a = p.parse_args(argv)
    from dotenv import load_dotenv

    load_dotenv(a.env_file, override=False)
    a.athlete = a.athlete or settings.athlete_id()
    missing = [
        k for k in ("DATABASE_URL", "DISCORD_BOT_TOKEN") if not os.environ.get(k)
    ]
    if missing:
        print(json.dumps({"status": "missing_configuration", "keys": missing}))
        return 1
    from trainer.migrate import open_database
    from trainer.post_workout_review import DiscordAPI, ReviewStore

    db = open_database(os.environ["DATABASE_URL"])
    store = ReviewStore(db, a.athlete)
    try:
        scope = store.load().get(STATE_KEY) or {}
        channel = (
            settings.get("discord", "coach_channel_id")
            or os.environ.get("DISCORD_CHANNEL_ID")
            or scope.get("channel_id")
        )
        user = (
            settings.get("discord", "athlete_user_id")
            or os.environ.get("DISCORD_ATHLETE_USER_ID")
            or scope.get("user_id")
        )
        if (
            not channel
            or not user
            or (
                scope
                and (scope.get("channel_id"), scope.get("user_id"))
                != (str(channel), str(user))
            )
        ):
            print(json.dumps({"status": "discord_scope_mismatch"}))
            return 1
        api = DiscordAPI(os.environ["DISCORD_BOT_TOKEN"], channel, user)
        api.check()
        now = datetime.now(UTC)
        if a.commit:
            # Same singleton lock as the worker, so a scheduled run can't interleave.
            with db.get_cursor() as lock:
                lock.execute(
                    "SELECT pg_try_advisory_xact_lock(hashtext(%s)) AS acquired",
                    ("trainer:reviews:" + a.athlete,),
                )
                if not lock.fetchone()["acquired"]:
                    print(json.dumps({"status": "already_running"}))
                    return 1
                report = run(store, api, now, a.days, commit=True)
        else:
            report = run(store, api, now, a.days, commit=False)
        for row in report.get("mapped", []):
            line = {
                "message_at": row["message_at"],
                "session": row["session"],
                "phase": row["phase"],
                "effort_0_10": row["feedback"]["effort_0_10"],
            }
            if not a.no_text:
                line["preview"] = row["feedback"]["text"][:120]
            print(json.dumps(line, ensure_ascii=False))
        print(
            json.dumps(
                {
                    "status": report["status"],
                    "messages_scanned": report.get("messages_scanned", 0),
                    "would_import"
                    if report["status"] == "dry_run"
                    else "imported": len(report.get("mapped", [])),
                    "skipped": report.get("skipped", {}),
                }
            )
        )
        return 0
    except Exception as exc:  # noqa: BLE001 - top-level CLI handler reports the error type only
        print(json.dumps({"status": "failed", "error_type": type(exc).__name__}))
        return 1
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())
