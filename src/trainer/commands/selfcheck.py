"""Pre-run safety check: imports, settings, and database schema compatibility.

Replaces running the repository test suite before scheduled jobs once the
trainer is installed as a package without ``tests/``.
"""

import argparse
import importlib
import json
import os
from pathlib import Path
import pkgutil
import sys

import psycopg2

import trainer
from trainer import migrate, settings


def check_imports():
    """Import every module in the ``trainer`` package; return any failures."""
    failures = []
    for info in pkgutil.walk_packages(trainer.__path__, prefix="trainer."):
        try:
            importlib.import_module(info.name)
        except Exception as exc:  # noqa: BLE001 - report every broken import in selfcheck
            failures.append({"module": info.name, "error": type(exc).__name__})
    return failures


def run_selfcheck(*, offline=False, env_file=None):
    """Run import, settings, and (unless offline) database checks.

    Returns ``(ok, report)``. Output never includes secrets or database hostnames.
    """
    if env_file is not None:
        from dotenv import load_dotenv

        load_dotenv(env_file, override=False)
    checks = {}
    import_failures = check_imports()
    checks["imports"] = (
        {"status": "ok"}
        if not import_failures
        else {"status": "failed", "failures": import_failures}
    )

    try:
        loaded = settings.load()
        checks["settings"] = {
            "status": "ok",
            "sections": sorted(k for k, v in loaded.items() if v),
        }
    except settings.SettingsError as exc:
        checks["settings"] = {"status": "failed", "error": str(exc)}

    if offline:
        checks["database"] = {"status": "skipped"}
    elif not os.environ.get("DATABASE_URL"):
        checks["database"] = {"status": "failed", "error": "DATABASE_URL is not set"}
    else:
        from trainer.db import Database

        db = Database(os.environ["DATABASE_URL"])
        try:
            migrate.check(db)
            checks["database"] = {"status": "ok"}
        except migrate.SchemaError as exc:
            checks["database"] = {"status": "failed", "error": str(exc)}
        except psycopg2.Error as exc:
            checks["database"] = {
                "status": "failed",
                "error": f"can't read the database ({type(exc).__name__})",
            }
        finally:
            db.close()

    ok = all(item["status"] in ("ok", "skipped") for item in checks.values())
    return ok, {"status": "ok" if ok else "failed", "checks": checks}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--offline",
        action="store_true",
        help="check package imports and settings without connecting to PostgreSQL",
    )
    parser.add_argument(
        "--env-file",
        type=Path,
        default=settings.env_file(),
        help="path to the .env file to load before checking",
    )
    args = parser.parse_args(argv)
    ok, report = run_selfcheck(offline=args.offline, env_file=args.env_file)
    print(json.dumps(report, indent=2))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
