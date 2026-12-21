#!/usr/bin/env python3
"""Find missed context in the trainer Discord channel, and attach it once the athlete confirms.

search  Read-only. Reads the trainer channel recorded in the review state (no
        other channel can be named) and lists matching messages with the
        workouts each could attach to. Writes nothing, sends nothing.
attach  Saves one message as feedback on one workout. Without --confirm it only
        previews; --confirm writes to PostgreSQL and is for after the athlete has said yes.
        It never posts to Discord.

See docs/TRAINER_QUERIES.md ("Missed Discord context").
"""

import argparse
import copy
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path

from trainer import settings
from trainer import discord_history
from trainer.discord_checkins import STATE_KEY

UTC = timezone.utc
SAFE = {
    "discord_history_range_invalid",
    "query_limit_out_of_range",
    "discord_history_channel_scope",
    "discord_message_id_invalid",
    "discord_history_phase_invalid",
    "discord_history_session_unknown",
    "discord_history_not_athlete_message",
    "discord_history_empty_message",
    "discord_history_already_attached",
    "discord_history_naive_time",
    "discord_http_404",
    "discord_http_403",
}


def window(args, now):
    until = discord_history.parse_day(args.until, end=True) if args.until else now
    since = (
        discord_history.parse_day(args.since)
        if args.since
        else until - timedelta(days=args.days)
    )
    return since, until


def run_search(discord, state, args, now):
    since, until = window(args, now)
    result = discord_history.search(
        discord,
        state,
        since,
        until,
        keywords=args.keyword,
        include_bot=args.include_bot,
        limit=args.limit,
    )
    if args.no_text:
        for hit in result["results"]:
            hit.pop("text", None)
    return result


def run_attach(discord, store, args, now):
    """Preview by default; with confirm=True, saves under the worker's lock."""
    msg = discord.message(args.message_id)
    state = copy.deepcopy(store.load()[STATE_KEY])
    saved = discord_history.attach(state, msg, args.session, now, args.phase)
    if not args.confirm:
        return {
            "status": "preview_not_saved",
            "would_attach": saved,
            "text": msg.get("content", "")[:1000],
            "next": "Ask the athlete; rerun with --confirm only after they agree.",
        }
    store.save_locked(
        lambda root: discord_history.attach(root, msg, args.session, now, args.phase)
    )
    return {"status": "attached", "attached": saved}


class Store:
    def __init__(self, db, athlete):
        from trainer.state_store import StateStore

        self.db, self.athlete = db, athlete
        self.states = StateStore(db, athlete)

    def load(self):
        return self.states.state()

    def save_locked(self, change):
        """Re-read, change and write the review state in one row-locked transaction.

        Also takes the review worker's singleton lock, so a scheduled run (which
        holds it for its whole read-modify-write) can't interleave.
        """
        from trainer.state_store import save_key

        with self.states.locked() as tx:
            tx.cursor.execute(
                "SELECT pg_try_advisory_xact_lock(hashtext(%s)) AS acquired",
                ("trainer:reviews:" + self.athlete,),
            )
            if not tx.cursor.fetchone()["acquired"]:
                raise RuntimeError("already_running")
            state = tx.state[STATE_KEY]
            change(state)
            save_key(tx.cursor, self.athlete, STATE_KEY, state)


def parser():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--env-file", type=Path, default=settings.env_file())
    p.add_argument("--athlete", help="default: athlete.id in the settings")
    sub = p.add_subparsers(dest="command", required=True)
    s = sub.add_parser("search", help="Read-only search of the trainer channel")
    s.add_argument("--days", type=int, default=14, help="Window ending at --until")
    s.add_argument("--since", help="YYYY-MM-DD (UTC) or ISO time with offset")
    s.add_argument("--until", help="YYYY-MM-DD (inclusive, UTC) or ISO time")
    s.add_argument(
        "--keyword",
        action="append",
        default=[],
        help="Match any (case-insensitive word start); repeatable. Omit for all.",
    )
    s.add_argument("--include-bot", action="store_true", help="Also show bot posts")
    s.add_argument("--limit", type=int, default=20)
    s.add_argument("--no-text", action="store_true", help="Hide message text")
    a = sub.add_parser("attach", help="Attach one message as workout feedback")
    a.add_argument("--message-id", required=True)
    a.add_argument("--session", required=True, help="session_id from a proposal")
    a.add_argument("--phase", default="post", choices=discord_history.PHASES)
    a.add_argument(
        "--confirm",
        action="store_true",
        help="Write it (only after the athlete agrees)",
    )
    return p


def main(argv=None):
    args = parser().parse_args(argv)
    from dotenv import load_dotenv

    load_dotenv(args.env_file, override=False)
    args.athlete = args.athlete or settings.athlete_id()
    missing = [
        k for k in ("DATABASE_URL", "DISCORD_BOT_TOKEN") if not os.environ.get(k)
    ]
    if missing:
        print(json.dumps({"status": "missing_configuration", "keys": missing}))
        return 1
    from trainer.migrate import open_database
    from trainer.discord_checkins import DiscordAPI

    db = open_database(os.environ["DATABASE_URL"])
    store = Store(db, args.athlete)
    try:
        state = store.load().get(STATE_KEY)
        if not state:
            print(json.dumps({"status": "not_initialized"}))
            return 1
        # The trainer channel is the one the review worker uses; no other can be named.
        channel, user = state.get("channel_id"), state.get("user_id")
        env_channel = settings.get("discord", "coach_channel_id") or os.environ.get(
            "DISCORD_CHANNEL_ID"
        )
        if not channel or not user or (env_channel and env_channel != str(channel)):
            print(json.dumps({"status": "discord_scope_mismatch"}))
            return 1
        discord = discord_history.ReadOnlyDiscord(
            DiscordAPI(os.environ["DISCORD_BOT_TOKEN"], channel, user)
        )
        discord.check()
        now = datetime.now(UTC)
        if args.command == "search":
            result = run_search(discord, state, args, now)
        else:
            result = run_attach(discord, store, args, now)
        print(json.dumps(result, indent=2, ensure_ascii=False))
        return 0
    except Exception as exc:  # noqa: BLE001 - top-level CLI handler reports the error type only
        # Never echo the token, response bodies or message text in errors.
        reason = str(exc) if str(exc) in SAFE | {"already_running"} else None
        print(
            json.dumps(
                {"status": "failed", "reason": reason or type(exc).__name__},
            )
        )
        return 1
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())
