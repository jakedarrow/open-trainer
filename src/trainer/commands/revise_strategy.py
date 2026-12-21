#!/usr/bin/env python3
"""Preview/record a user-approved strategy revision. No external publication."""

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path

from trainer import settings
from trainer.commands.query import private_json
from trainer.training_strategy import (
    StrategyStore,
    StrategyError,
    validate,
    revise,
    status,
)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--env-file", type=Path, default=settings.env_file())
    p.add_argument("--athlete", help="default: athlete.id in the settings")
    p.add_argument("--output", type=Path)
    sub = p.add_subparsers(dest="command", required=True)
    for name in ("status", "preview", "commit"):
        q = sub.add_parser(name)
        if name != "status":
            q.add_argument("--file", type=Path, required=True)
    a = p.parse_args()
    from dotenv import load_dotenv

    load_dotenv(a.env_file)
    a.athlete = a.athlete or settings.athlete_id()
    if not os.environ.get("DATABASE_URL"):
        raise SystemExit("Explicit DATABASE_URL required")
    from trainer.migrate import open_database

    db = open_database(os.environ["DATABASE_URL"])
    store = StrategyStore(db, a.athlete)
    try:
        now = datetime.now(timezone.utc)
        if a.command == "status":
            result = status(store.read())
        else:
            if a.file.stat().st_size > 256 * 1024:
                raise StrategyError("strategy_input_too_large")
            request = validate(json.loads(a.file.read_text()), a.athlete)
            if a.command == "commit":
                result = store.commit(request, now)
            else:
                state = store.read()
                proposed, result = revise(state, request, now)
                result = dict(
                    result,
                    preview_only=True,
                    before=state["athlete_goals_v1"]["macrocycle_plan"],
                    proposed=proposed["athlete_goals_v1"]["macrocycle_plan"],
                )
        if a.output:
            private_json(a.output, result)
            print(json.dumps({"status": "saved_private_json", "path": str(a.output)}))
        else:
            print(json.dumps(result, indent=2))
        return 0
    except StrategyError as e:
        print(json.dumps({"status": "failed", "reason": str(e)}))
        return 1
    except Exception as e:  # noqa: BLE001 - top-level CLI handler reports the error type only
        print(json.dumps({"status": "failed", "reason": type(e).__name__}))
        return 1
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())
