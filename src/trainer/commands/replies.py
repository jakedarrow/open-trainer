#!/usr/bin/env python3
"""List check-in replies nobody has dealt with, and close them with an outcome.

list    Read-only. Open replies, newest first, with possible pain that no tracked
        concern covers.
close   Marks replies as dealt with. Saves only that: no plan, concern or Discord
        message changes. --note says what was decided; it is required unless nothing
        was needed and the reply mentions no new pain.
reopen  Undoes close.

See docs/POST_WORKOUT_REVIEWS.md ("Dealing with replies").
"""

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path

from trainer import checkin_replies, settings
from trainer.checkin_replies import ReplyError
from trainer.commands.discord_history import Store
from trainer.discord_checkins import STATE_KEY
from trainer.injury_phases import records


def run(store, args, now):
    state = store.load()
    if not state.get(STATE_KEY):
        raise ReplyError("not_initialized")
    book = records(state)
    if args.command == "list":
        return checkin_replies.open_replies(state[STATE_KEY], book, now, args.limit)
    result = {}

    def change(review):
        if args.command == "close":
            done = checkin_replies.close(
                review, book, args.message_id, args.outcome, args.note, now
            )
        else:
            done = checkin_replies.reopen(review, args.message_id, now)
        result.update(done)

    store.save_locked(change)
    return result


def limit(value):
    number = int(value)
    if not 1 <= number <= 200:
        raise argparse.ArgumentTypeError("must be 1 to 200")
    return number


def parser():
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    p.add_argument("--env-file", type=Path, default=settings.env_file())
    p.add_argument("--athlete", help="default: athlete.id in the settings")
    sub = p.add_subparsers(dest="command", required=True)
    q = sub.add_parser("list", help="Read-only list of open replies")
    q.add_argument("--limit", type=limit, default=20)
    q = sub.add_parser("close", help="Mark replies as dealt with")
    q.add_argument("message_id", nargs="+")
    q.add_argument("--outcome", required=True, choices=checkin_replies.OUTCOMES)
    q.add_argument("--note", help="What was decided, in one line")
    q = sub.add_parser("reopen", help="Undo close")
    q.add_argument("message_id", nargs="+")
    return p


def main(argv=None):
    args = parser().parse_args(argv)
    from dotenv import load_dotenv

    load_dotenv(args.env_file, override=False)
    args.athlete = args.athlete or settings.athlete_id()
    if not os.environ.get("DATABASE_URL"):
        raise SystemExit("Explicit DATABASE_URL required")
    from trainer.migrate import open_database

    db = open_database(os.environ["DATABASE_URL"])
    try:
        result = run(Store(db, args.athlete), args, datetime.now(timezone.utc))
        print(json.dumps(result, indent=2, ensure_ascii=False))
        return 0
    except Exception as exc:  # noqa: BLE001 - top-level CLI handler never echoes reply text
        known = isinstance(exc, ReplyError) or str(exc) == "already_running"
        reason = str(exc) if known else type(exc).__name__
        print(json.dumps({"status": "failed", "reason": reason}))
        return 1
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())
