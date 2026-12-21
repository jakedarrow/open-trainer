#!/usr/bin/env python3
"""Copy concerns, approved programs and check-in sessions from bot_state into
their tables (migrations/008_bot_state_tables.sql).

    python scripts/backfill_bot_state_tables.py --dry-run   # counts only, read-only
    python scripts/backfill_bot_state_tables.py             # copy and check

Copies, never moves: bot_state is not changed. Safe to rerun; each run rewrites
the tables from bot_state's current value. Each athlete is copied in one
transaction holding its bot_state row lock, then read back through the tables
and compared with bot_state; any difference rolls that athlete back and exits 1.
Prints counts and statuses only, never the data.
"""

import argparse
import json
import os
from pathlib import Path
import sys

from trainer import settings


def athletes(c):
    c.execute("SELECT athlete_id FROM bot_state ORDER BY athlete_id")
    return [r["athlete_id"] for r in c.fetchall()]


def run(db, dry_run, out=print):
    """Report (dry run) or copy every athlete; returns the exit code."""
    import psycopg2

    from trainer import state_store

    if dry_run:
        with db.get_connection() as conn:
            # One snapshot for the whole report, so a write landing mid-report
            # can't make a group look 'differs' or 'stale'.
            conn.set_session(readonly=True, isolation_level="REPEATABLE READ")
            try:
                from psycopg2.extras import RealDictCursor

                with conn.cursor(cursor_factory=RealDictCursor) as c:
                    ready = state_store.tables_ready(c)
                    report = {a: state_store.table_status(c, a) for a in athletes(c)}
            finally:
                conn.rollback()
                conn.set_session(readonly=False, isolation_level="DEFAULT")
        out(
            json.dumps(
                {
                    "mode": "dry_run",
                    "migration_008_applied": ready,
                    "athletes": report,
                },
                indent=2,
            )
        )
        return 0
    with db.get_cursor() as c:
        if not state_store.tables_ready(c):
            out(json.dumps({"status": "migration_008_not_applied"}))
            return 2
        ids = athletes(c)
    report, code = {}, 0
    for athlete in ids:
        try:
            with db.get_cursor() as c:
                report[athlete] = state_store.backfill(c, athlete)
        except (RuntimeError, ValueError) as exc:
            report[athlete] = {"error": str(exc)}
            code = 1
        except psycopg2.Error as exc:  # this athlete rolled back; report, go on
            report[athlete] = {"error": type(exc).__name__}
            code = 1
    out(json.dumps({"mode": "backfill", "athletes": report}, indent=2))
    return code


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument(
        "--dry-run", action="store_true", help="report counts, write nothing"
    )
    p.add_argument("--env-file", type=Path, default=settings.env_file())
    a = p.parse_args(argv)
    from dotenv import load_dotenv

    load_dotenv(a.env_file)
    if not os.environ.get("DATABASE_URL"):
        print(json.dumps({"status": "missing_configuration", "keys": ["DATABASE_URL"]}))
        return 1
    from trainer.migrate import open_database

    db = open_database(os.environ["DATABASE_URL"])
    try:
        return run(db, a.dry_run)
    finally:
        db.close()


if __name__ == "__main__":
    sys.exit(main())
