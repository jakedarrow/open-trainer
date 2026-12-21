"""Show or apply database migrations. Without --apply it only reports.

    trainer migrate                                  what has run and what is pending
    trainer migrate --apply --restore-point NAME     run the pending migrations
    trainer migrate --baseline 009                   check that 001 to 009 are really there
    trainer migrate --baseline 009 --apply --restore-point NAME     ... and record them
    trainer migrate --rebaseline-squash              verify and preview switching to a squashed 001 baseline
    trainer migrate --rebaseline-squash --apply --restore-point NAME  ... and replace schema_migrations

NAME is the database backup or snapshot branch taken just before, to go back to if needed. An
empty database doesn't need one. See docs/DATABASE.md.
"""

import argparse
import json
import os
from pathlib import Path

import psycopg2

from trainer import migrate, settings


def main(argv=None):
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    p.add_argument("--env-file", type=Path, default=settings.env_file())
    p.add_argument("--apply", action="store_true", help="write to the database")
    p.add_argument("--baseline", type=int, metavar="NNN")
    p.add_argument(
        "--rebaseline-squash",
        action="store_true",
        help="verify live schema against a single squashed 001 baseline and replace schema_migrations",
    )
    p.add_argument("--restore-point", metavar="NAME")
    a = p.parse_args(argv)
    from dotenv import load_dotenv

    load_dotenv(a.env_file)
    if not os.environ.get("DATABASE_URL"):
        raise SystemExit("Explicit DATABASE_URL required")
    from trainer.db import Database

    db = Database(os.environ["DATABASE_URL"])
    try:
        before = migrate.status(db)
        if a.apply and not before["empty"] and not (a.restore_point or "").strip():
            raise migrate.SchemaError(
                "take a database backup or branch first and name it with --restore-point"
            )
        if a.baseline is not None and a.rebaseline_squash:
            raise migrate.SchemaError(
                "pass either --baseline or --rebaseline-squash, not both"
            )
        result = {}
        if a.rebaseline_squash:
            outcome = migrate.rebaseline_squash(db, write=a.apply)
            result = {
                "rebased_from" if a.apply else "would_replace": outcome["previous"],
                "baseline": outcome["baseline"],
            }
        elif a.baseline is not None:
            names = migrate.baseline(db, a.baseline, write=a.apply)
            result = {
                "matches": f"001 to {a.baseline:03d}",
                "recorded" if a.apply else "would_record": names,
            }
        elif a.apply:
            result = {"applied": migrate.apply(db)}
        print(json.dumps({"status": "ok", **result, **migrate.status(db)}, indent=2))
        return 0
    except migrate.SchemaError as exc:
        print(json.dumps({"status": "refused", "reason": str(exc)}, indent=2))
        return 1
    except psycopg2.Error as exc:
        # The failed migration undid itself; the status shows which ones did run.
        reason = exc.diag.message_primary or type(exc).__name__
        result = {"status": "failed", "reason": reason}
        try:
            result.update(migrate.status(db))
        except (migrate.SchemaError, psycopg2.Error):
            pass
        print(json.dumps(result, indent=2))
        return 1
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())
