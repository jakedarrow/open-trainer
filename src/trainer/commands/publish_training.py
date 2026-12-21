#!/usr/bin/env python3
"""Approved-program publication: one plan file for Calendar, Hevy and Watch.

The coaching session proposes the program and runs this only after the athlete approves it.

Calendar writes stay with the coaching session's connected Calendar tool (claim requests
in, readback snapshots back). This command writes Hevy routines and the typed Watch
document, and never calls Google Calendar.
"""

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path

from trainer import settings
from trainer.commands.query import private_json
from trainer.coaching_publication import (
    PublicationStore,
    PublicationError,
    validate_manifest,
    current_approval,
    keep_opt_outs,
    calendar_reads,
    publication_status,
    preview,
    stage,
    claim,
    verify,
    abandon,
)
from trainer.program_publication import (
    PlanError,
    HevyClient,
    build_plan,
    finalize_plan,
    needs_hevy_catalog,
    publication_receipt,
    sync_hevy,
)

COMMANDS = (
    "validate",
    "preview",
    "stage",
    "hevy",
    "claim",
    "verify",
    "commit",
    "check",
    "status",
    "receipt",
    "abandon",
)


def parser():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--env-file", type=Path, default=settings.env_file())
    p.add_argument("--athlete", help="default: athlete.id in the settings")
    p.add_argument("--output", type=Path)
    sub = p.add_subparsers(dest="command", required=True)
    for name in COMMANDS:
        q = sub.add_parser(name)
        if name == "validate":
            q.add_argument("--plan", type=Path, required=True)
        if name in ("preview", "stage"):
            source = q.add_mutually_exclusive_group(required=True)
            source.add_argument(
                "--plan", type=Path, help="plan file covering Calendar, Hevy and Watch"
            )
            source.add_argument(
                "--file", type=Path, help="Calendar-only manifest (older workflow)"
            )
        if name in ("preview", "claim", "verify", "commit", "check"):
            q.add_argument("--snapshot", type=Path, required=True)
        if name == "claim":
            q.add_argument("--session-id", required=True)
        if name == "abandon":
            q.add_argument(
                "--reason", required=True, help="why the staged save is set aside"
            )
    return p


def read_json(path):
    if path.stat().st_size > 2 * 1024 * 1024:
        raise PublicationError("publication_input_too_large")
    return json.loads(path.read_text())


def hevy_client():
    return HevyClient(os.environ.get("HEVY_API_KEY"))


def load_plan(store, path, athlete, now, state=None):
    plan = read_json(path)
    state = store.read() if state is None else state
    catalog = hevy_client().templates() if needs_hevy_catalog(plan) else None
    return build_plan(state, plan, athlete, now, catalog=catalog)


def run(a, db, store, now):
    snapshot = read_json(a.snapshot) if getattr(a, "snapshot", None) else None
    if a.command == "validate":
        state = store.read()
        manifest, report = load_plan(store, a.plan, a.athlete, now, state)
        result = {
            "status": "valid",
            "plan": report,
            # What preview --plan compares before anything is staged.
            "calendar_reads": calendar_reads(state, manifest["sessions"]),
        }
        if a.output:
            result["manifest"] = manifest
        return result
    if a.command in ("preview", "stage"):
        report, kept = None, []
        if a.plan:
            manifest, report = load_plan(store, a.plan, a.athlete, now)
        else:
            raw = read_json(a.file)
            kept = keep_opt_outs(
                (raw.get("sessions") if isinstance(raw, dict) else None) or [],
                current_approval(store.read()),
            )
            manifest = validate_manifest(raw, a.athlete)
        if a.command == "stage":
            result = {"status": store.mutate(lambda s: stage(s, manifest, now))}
        else:
            actions = preview(store.read(), manifest, snapshot, now)
            result = {
                "actions": actions,
                "consistent": all(x["action"] == "verify" for x in actions),
            }
        if report:
            result["plan"] = report
        elif kept:
            result["tracking_opt_outs_kept"] = kept
        return result
    if a.command == "hevy":
        return sync_hevy(store, hevy_client(), lambda: datetime.now(timezone.utc))
    if a.command == "abandon":
        record = store.mutate(lambda s: abandon(s, a.reason, now))
        return {
            "status": "abandoned",
            "active_approval_id": (current_approval(store.read()) or {}).get(
                "approval_id"
            ),
            "abandoned": record,
        }
    if a.command == "claim":
        return store.mutate(lambda s: claim(s, a.session_id, snapshot, now))
    if a.command == "verify":
        return {"unverified_sessions": store.mutate(lambda s: verify(s, snapshot, now))}
    if a.command == "commit":
        approval = store.mutate(lambda s: finalize_plan(s, snapshot, now))
        receipt = publication_receipt(approval)
        if (approval.get("implementation_state") or {}).get("watch_running_workouts"):
            from trainer.running_workout_delivery import read_running_workouts

            served = read_running_workouts(
                db, a.athlete
            )  # the same read the phone uses
            receipt["watch"]["readback"] = dict(
                approval_id=served["approval_id"],
                workouts=len(served["workouts"]),
                matches=served["approval_id"] == approval["approval_id"],
            )
        return {"status": "published", **receipt}
    state = store.read()
    if a.command == "status":
        return publication_status(state)
    if a.command == "receipt":
        return publication_receipt(current_approval(state))
    approval = current_approval(state)  # check
    if not approval:
        raise PublicationError("no_approved_program")
    actions = preview(state, {"sessions": approval["plan"]["days"]}, snapshot, now)
    return {
        "actions": actions,
        "consistent": all(x["action"] == "verify" for x in actions),
    }


def main(argv=None):
    a = parser().parse_args(argv)
    from dotenv import load_dotenv

    load_dotenv(a.env_file)
    a.athlete = a.athlete or settings.athlete_id()
    if not os.environ.get("DATABASE_URL"):
        raise SystemExit("Explicit DATABASE_URL required")
    from trainer.migrate import open_database

    db = open_database(os.environ["DATABASE_URL"])
    store = PublicationStore(db, a.athlete)
    try:
        result = run(a, db, store, datetime.now(timezone.utc))
        if a.output:
            private_json(a.output, result)
            print(json.dumps({"status": "saved_private_json", "path": str(a.output)}))
        else:
            print(json.dumps(result, indent=2, ensure_ascii=False))
        return 0
    except PlanError as e:
        print(
            json.dumps(
                {"status": "failed", "reason": str(e), "problems": e.problems},
                indent=2,
                ensure_ascii=False,
            )
        )
        return 1
    except PublicationError as e:
        print(json.dumps({"status": "failed", "reason": str(e)}))
        return 1
    except Exception as e:  # noqa: BLE001 - top-level CLI handler reports the error type only
        print(json.dumps({"status": "failed", "reason": type(e).__name__}))
        return 1
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())
