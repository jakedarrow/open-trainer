"""Exit 0 when the primary runner ran JOB successfully within its window, so fallback skips.

    python scripts/pi_recently_ran.py checkins|ingestion

Any other outcome exits 1 and GitHub runs the job as before: the Pi is late or
has never run it, DATABASE_URL is missing, the driver or table is missing, the
database can't be reached, or anything else goes wrong. A broken check never
stops the jobs. Needs only a Postgres driver (psycopg2), not the job's
dependencies, so the workflows run it before installing those. Read-only.
"""

import sys


SKIP, RUN = 0, 1


def decide(job, connect, url):
    """SKIP or RUN, and why. `connect(url)` returns a DB-API connection."""
    from trainer.job_heartbeat import JOBS, check_pi_recent

    if job not in JOBS:
        return RUN, "unknown_job"
    if not url:
        return RUN, "no_database_url"
    try:
        conn = connect(url)
        try:
            with conn.cursor() as cur:
                recent = check_pi_recent(cur, job)
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001 - any check failure means run the job
        return RUN, "check_failed_" + type(exc).__name__
    return (SKIP, "pi_recent") if recent else (RUN, "pi_not_recent")


def main(argv=None):
    import os

    argv = sys.argv[1:] if argv is None else argv
    job = argv[0] if len(argv) == 1 else ""
    try:

        def connect(url):
            import psycopg2

            return psycopg2.connect(url, connect_timeout=10)

        code, reason = decide(job, connect, os.environ.get("DATABASE_URL"))
    except Exception as exc:  # noqa: BLE001 - any check failure means run the job
        code, reason = RUN, "check_failed_" + type(exc).__name__
    # Status only: never the URL or a database error message.
    print(f"{job or '?'}: {'skip' if code == SKIP else 'run'} ({reason})")
    return code


if __name__ == "__main__":
    raise SystemExit(main())
