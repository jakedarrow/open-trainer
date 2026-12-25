#!/usr/bin/env python3
"""Targeted trainer queries and compact decision handoffs. No report generation."""

import argparse
import json
import os
from pathlib import Path

from trainer import settings


def private_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        os.fchmod(f.fileno(), 0o600)
        json.dump(value, f, indent=2, ensure_ascii=False)
        f.write("\n")


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--env-file", type=Path, default=settings.env_file())
    p.add_argument("--athlete", help="default: athlete.id in the settings")
    p.add_argument(
        "--output",
        type=Path,
        help="Optional private JSON output; otherwise returns JSON on stdout",
    )
    sub = p.add_subparsers(dest="command", required=True)
    for resource in (
        "workouts",
        "exercise",
        "exposure",
        "steps",
        "feedback",
        "rings",
        "weight",
        "nutrition",
        "recovery",
        "runs",
    ):
        q = sub.add_parser(resource)
        q.add_argument(
            "--days",
            type=int,
            default=7
            if resource in ("steps", "rings")
            else 90
            if resource == "exercise"
            else 28
            if resource == "weight"
            else 7
            if resource == "nutrition"
            else 14,
        )
        if resource in ("workouts", "exercise", "feedback", "runs"):
            q.add_argument(
                "--limit", type=int, default=3 if resource == "exercise" else 20
            )
        if resource == "exercise":
            q.add_argument("--name", required=True)
        if resource == "exposure":
            q.add_argument(
                "--planned",
                type=Path,
                help="Explicit unpublished sessions; see query reference",
            )
    q = sub.add_parser(
        "options", help="Library shortlist for a slot under recorded gear/constraints"
    )
    q.add_argument(
        "--days", type=int, default=28, help="Window for recently performed movements"
    )
    q.add_argument(
        "--pattern",
        dest="patterns",
        action="append",
        default=[],
        help="Movement pattern (repeatable)",
    )
    q.add_argument(
        "--muscle",
        dest="muscles",
        action="append",
        default=[],
        help="Primary muscle (repeatable)",
    )
    q.add_argument(
        "--modality",
        default="strength",
        help="strength|prehab|mobility|conditioning ('' for any)",
    )
    q.add_argument(
        "--location",
        help="Location id from training_environment (default location if omitted)",
    )
    q.add_argument(
        "--planned",
        type=Path,
        help="Check planned sessions (same format as exposure --planned)",
    )
    q.add_argument(
        "--proposed-entries",
        type=Path,
        help="New library entries a planned session introduces ({exercise_id: entry})",
    )
    q = sub.add_parser(
        "adherence", help="Approved plan vs synced workouts, per day (read-only)"
    )
    q.add_argument("--days", type=int, default=14)
    q.add_argument(
        "--external",
        action="store_true",
        help="Also read the linked Hevy routines (read-only GET) when no spec is stored",
    )
    q = sub.add_parser(
        "progression", help="Best working set per exercise by Monday-Sunday week"
    )
    q.add_argument("--weeks", type=int, default=8)
    q = sub.add_parser(
        "metrics",
        help="Read-only strength spider, benchmarks, unified load/ACWR, aerobic efficiency & recovery",
    )
    q.add_argument("--days", type=int, default=90)
    q.add_argument(
        "--baseline",
        choices=("general_pop", "trained", "openpowerlifting"),
        default="trained",
    )
    q.add_argument("--mode", choices=("current", "peak"), default="current")
    for resource in ("plan", "goals", "symptoms", "injuries"):
        sub.add_parser(resource)
    sub.add_parser("health").add_argument(
        "--external",
        action="store_true",
        help="Also read GitHub metadata/public upload liveness",
    )
    journal = sub.add_parser("handoff")
    journal.add_argument(
        "--file", type=Path, help="Save explicit decision record; omit to read"
    )
    journal.add_argument("--history", type=int, default=1)
    args = p.parse_args(argv)
    from dotenv import load_dotenv

    load_dotenv(args.env_file, override=False)
    args.athlete = args.athlete or settings.athlete_id()
    if not os.environ.get("DATABASE_URL"):
        print(json.dumps({"status": "configuration_required", "key": "DATABASE_URL"}))
        return 1
    from trainer.migrate import open_database

    db = open_database(os.environ["DATABASE_URL"])
    try:
        if args.command == "handoff":
            from trainer.trainer_handoffs import HandoffJournal

            journal = HandoffJournal(db, args.athlete)
            if args.file:
                if args.file.stat().st_size > 128 * 1024:
                    raise ValueError("handoff_too_large")
                result = journal.save(json.loads(args.file.read_text()))
            else:
                result = journal.read(args.history)
        else:
            from trainer.trainer_queries import TrainerQueries

            options = {
                k: getattr(args, k)
                for k in (
                    "days",
                    "limit",
                    "name",
                    "external",
                    "patterns",
                    "muscles",
                    "modality",
                    "location",
                    "baseline",
                    "mode",
                )
                if hasattr(args, k)
            }
            if args.command == "progression":
                if not 1 <= args.weeks <= 52:
                    raise ValueError("query_limit_out_of_range")
                options["days"] = args.weeks * 7
            if getattr(args, "planned", None):
                if args.planned.stat().st_size > 256 * 1024:
                    raise ValueError("planned_strength_too_large")
                options["planned"] = json.loads(args.planned.read_text())
            if getattr(args, "proposed_entries", None):
                if args.proposed_entries.stat().st_size > 128 * 1024:
                    raise ValueError("proposed_entries_too_large")
                options["proposed_entries"] = json.loads(
                    args.proposed_entries.read_text()
                )
            result = TrainerQueries(db, args.athlete).query(args.command, **options)
        if args.output:
            private_json(args.output, result)
            print(
                json.dumps(
                    {"status": "saved_private_json", "path": str(args.output.resolve())}
                )
            )
        else:
            print(json.dumps(result, indent=2, ensure_ascii=False))
        return 0
    except Exception as exc:  # noqa: BLE001 - top-level CLI handler reports the error type only
        # Credentials and private source text must not leak through diagnostic errors.
        safe = {
            "unknown_query",
            "query_limit_out_of_range",
            "exercise_name_required",
            "athlete_scope_mismatch",
            "training_approval_required",
            "approval_changed",
            "decision_reference_missing",
            "resolution_evidence_required",
            "options_slot_required",
            "unknown_location",
        }
        print(
            json.dumps(
                {
                    "status": "failed",
                    "reason": str(exc) if str(exc) in safe else type(exc).__name__,
                }
            )
        )
        return 1
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())
