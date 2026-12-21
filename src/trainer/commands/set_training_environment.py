#!/usr/bin/env python3
"""Status/preview/commit a user-approved training environment (gear + movement constraints).

No Calendar, Hevy or program change. See docs/EXERCISE_SELECTION.md.
"""

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path

from trainer import settings
from trainer.commands.query import private_json
from trainer.training_environment import (
    EnvironmentStore,
    TrainingEnvironmentError,
    current,
    revise,
    validate,
)
from trainer.training_strategy import digest


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--env-file", type=Path, default=settings.env_file())
    p.add_argument("--athlete", help="default: athlete.id in the settings")
    p.add_argument("--output", type=Path)
    sub = p.add_subparsers(dest="command", required=True)
    for name in ("status", "preview", "commit"):
        q = sub.add_parser(name)
        if name != "status":
            q.add_argument("--file", type=Path, required=True)
    a = p.parse_args(argv)
    from dotenv import load_dotenv

    load_dotenv(a.env_file, override=False)
    a.athlete = a.athlete or settings.athlete_id()
    if not os.environ.get("DATABASE_URL"):
        raise SystemExit("Explicit DATABASE_URL required")
    from trainer.migrate import open_database

    db = open_database(os.environ["DATABASE_URL"])
    store = EnvironmentStore(db, a.athlete)
    try:
        now = datetime.now(timezone.utc)
        if a.command == "status":
            env = current(store.read())
            result = {"training_environment": env, "hash": digest(env) if env else None}
        else:
            if a.file.stat().st_size > 128 * 1024:
                raise TrainingEnvironmentError("environment_input_too_large")
            request = validate(json.loads(a.file.read_text()), a.athlete)
            if a.command == "commit":
                result = store.commit(request, now)
            else:
                state = store.read()
                _, result = revise(state, request, now)
                result = dict(
                    result,
                    preview_only=True,
                    before=current(state),
                    proposed=request["environment"],
                )
        if a.output:
            private_json(a.output, result)
            print(json.dumps({"status": "saved_private_json", "path": str(a.output)}))
        else:
            print(json.dumps(result, indent=2, ensure_ascii=False))
        return 0
    except TrainingEnvironmentError as e:
        print(json.dumps({"status": "failed", "reason": str(e)}))
        return 1
    except Exception as e:  # noqa: BLE001 - top-level CLI handler reports the error type only
        print(json.dumps({"status": "failed", "reason": type(e).__name__}))
        return 1
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())
