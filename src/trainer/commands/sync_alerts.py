#!/usr/bin/env python3
"""Preview, enable or snooze approved source-sync alerts. No training changes."""

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path

from trainer import settings
from trainer.commands.query import private_json
from trainer.sync_alerts import KEY, AlertStore, new_state, instant, set_offline, tick
from trainer.discord_checkins import DiscordAPI


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--env-file", type=Path, default=settings.env_file())
    p.add_argument("--athlete", help="default: athlete.id in the settings")
    p.add_argument("--output", type=Path)
    sub = p.add_subparsers(dest="command", required=True)
    sub.add_parser("preview")
    sub.add_parser("enable")
    sub.add_parser("disable")
    sub.add_parser("run")
    sub.add_parser("offline").add_argument(
        "--until", required=True, help="Aware ISO timestamp, or clear"
    )
    a = p.parse_args()
    from dotenv import load_dotenv

    load_dotenv(a.env_file)
    a.athlete = a.athlete or settings.athlete_id()
    required = ("DATABASE_URL",)
    if a.command in ("enable", "run"):
        required += ("DISCORD_BOT_TOKEN",)
    missing = [k for k in required if not os.environ.get(k)]
    if missing:
        print(json.dumps({"status": "missing_configuration", "keys": missing}))
        return 1
    from trainer.migrate import open_database

    db = open_database(os.environ["DATABASE_URL"])
    store = AlertStore(db, a.athlete)
    try:
        with db.get_cursor() as c:
            c.execute(
                "SELECT pg_try_advisory_xact_lock(hashtext(%s)) AS acquired",
                ("trainer:reviews:" + a.athlete,),
            )
            if not c.fetchone()["acquired"]:
                print(json.dumps({"status": "already_running"}))
                return 1
            root = store.root()
            state = root.get(KEY)
            now = datetime.now(timezone.utc)
            scope = root.get("post_workout_review_v1", {})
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
            if not channel or not user:
                raise ValueError("existing_discord_scope_required")
            if scope and (
                str(channel) != scope["channel_id"] or str(user) != scope["user_id"]
            ):
                raise ValueError("discord_scope_mismatch")
            api = DiscordAPI(os.environ.get("DISCORD_BOT_TOKEN", ""), channel, user)
            if a.command == "preview":
                # An unconfigured preview uses a hypothetical activation time but never saves it.
                class PreviewStore:
                    def root(self):
                        return {
                            **root,
                            KEY: {
                                **(state or new_state(now, api.channel, api.user)),
                                "enabled": True,
                            },
                        }

                    def evidence(self):
                        return store.evidence()

                result = tick(PreviewStore(), api, now, dry_run=True)
            elif a.command == "run":
                result = tick(store, api, now)
            else:
                if state and (
                    state["channel_id"] != api.channel or state["user_id"] != api.user
                ):
                    raise ValueError("discord_scope_mismatch")
                if a.command == "enable":
                    api.check()  # Verify the existing channel; sends nothing.
                    state = state or new_state(now, api.channel, api.user)
                    state["enabled"] = True
                else:
                    if not state:
                        raise ValueError("alerts_not_initialized")
                    if a.command == "disable":
                        state["enabled"] = False
                        # Disabled time is not evidence that a failure persisted.
                        state["incidents"] = {
                            k: v
                            for k, v in state["incidents"].items()
                            if v["delivery"] != "pending"
                        }
                    else:
                        until = None if a.until == "clear" else instant(a.until)
                        state = set_offline(state, until, now)
                store.save(state)
                result = dict(status=a.command, state=state)
            if a.output:
                private_json(a.output, result)
                print(
                    json.dumps({"status": "saved_private_json", "path": str(a.output)})
                )
            else:
                print(json.dumps(result, indent=2))
            return 0
    except Exception as exc:  # noqa: BLE001 - top-level CLI handler reports the error type only
        print(json.dumps({"status": "failed", "error_type": type(exc).__name__}))
        return 1
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())
